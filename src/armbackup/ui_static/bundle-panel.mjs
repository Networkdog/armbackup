import { backupHealth, relativeTime } from "./backup-view.mjs";
import { helpTipHtml } from "./action-tooltip.mjs";
import {
  renderAgentExecutionPipeline,
  renderAgentMemoryDialogBody,
  renderAgentPlanCard,
  renderAgentResultSummary,
} from "./agent-visualizer.mjs";
import {
  openNetworkBindingPicker,
  openResourcePicker,
  openTargetLocationPicker,
  pickerTriggerHtml,
  resourceHierarchy,
} from "./resource-picker.mjs";
import {
  restoreStepSectionHtml,
  scrollRestoreSectionIntoView,
} from "./restore-target.mjs";

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const key = (value) => String(value).toLowerCase();

const COMMON_LOCATIONS = [
  "koreacentral", "koreasouth", "japaneast", "japanwest",
  "eastasia", "southeastasia", "eastus", "eastus2", "westus2", "westeurope",
];

const UUID_RE = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;
const SAFE_SEGMENT_RE = /^[A-Za-z0-9_.-]+$/;

const PORTAL_TYPE_LABELS = {
  "microsoft.network/applicationgateways": "Application Gateway",
  "microsoft.network/loadbalancers": "Load Balancer",
  "microsoft.network/azurefirewalls": "Azure Firewall",
  "microsoft.network/firewallpolicies": "Firewall Policy",
  "microsoft.network/natgateways": "NAT Gateway",
  "microsoft.network/privatednszones": "Private DNS Zone",
  "microsoft.network/publicipaddresses": "Public IP",
  "microsoft.network/networkinterfaces": "Network Interface",
  "microsoft.network/applicationgatewaywebapplicationfirewallpolicies": "WAF Policy",
  "microsoft.network/networksecuritygroups": "NSG",
  "microsoft.network/routetables": "Route Table",
  "microsoft.network/virtualnetworks": "Virtual Network",
  "microsoft.cdn/profiles": "Front Door",
  "microsoft.compute/virtualmachines": "Virtual Machine",
  "microsoft.compute/virtualmachinescalesets": "VM Scale Set",
  "microsoft.compute/disks": "Managed Disk",
  "microsoft.web/sites": "App Service",
  "microsoft.web/serverfarms": "App Service Plan",
  "microsoft.app/containerapps": "Container App",
  "microsoft.app/managedenvironments": "Container Apps Env",
  "microsoft.containerservice/managedclusters": "AKS Cluster",
  "microsoft.keyvault/vaults": "Key Vault",
  "microsoft.storage/storageaccounts": "Storage Account",
  "microsoft.managedidentity/userassignedidentities": "Managed Identity",
};

function normalizeTopLevelArmResource(resourceId) {
  const raw = String(resourceId || "").trim();
  if (!raw.startsWith("/") || /[?#\\\s]/.test(raw)) return null;
  const parts = raw.split("/").filter(Boolean);
  if (parts.length < 8) return null;
  if (parts[0].toLowerCase() !== "subscriptions" || !UUID_RE.test(parts[1])) return null;
  if (parts[2].toLowerCase() !== "resourcegroups" || parts[4].toLowerCase() !== "providers") return null;
  const top = parts.slice(0, 8);
  if (top.some((seg) => seg === "." || seg === ".." || !SAFE_SEGMENT_RE.test(seg))) return null;
  const canonicalPath = [
    "",
    "subscriptions",
    top[1],
    "resourceGroups",
    encodeURIComponent(top[3]),
    "providers",
    encodeURIComponent(top[5]),
    encodeURIComponent(top[6]),
    encodeURIComponent(top[7]),
  ].join("/");
  const typeKey = `${top[5]}/${top[6]}`.toLowerCase();
  return {
    id: `/${["subscriptions", top[1], "resourceGroups", top[3], "providers", top[5], top[6], top[7]].join("/")}`,
    canonicalPath,
    name: top[7],
    typeKey,
    typeLabel: PORTAL_TYPE_LABELS[typeKey] || top[6],
  };
}

export function azurePortalResourceUrl(resourceId, tenantId = "") {
  const parsed = normalizeTopLevelArmResource(resourceId);
  if (!parsed) return "";
  const tenant = String(tenantId || "").trim();
  const tenantPrefix = UUID_RE.test(tenant) ? `@${tenant.toLowerCase()}/` : "";
  return `https://portal.azure.com/#${tenantPrefix}resource${parsed.canonicalPath}/overview`;
}

export function portalTargetLinks(result, tenantId = "") {
  if (!result || typeof result !== "object") return [];
  const rawPrimary = Array.isArray(result.primaryResourceIds) && result.primaryResourceIds.length
    ? result.primaryResourceIds
    : (result.targetId ? [result.targetId] : []);
  const rawAll = Array.isArray(result.resourceIds) && result.resourceIds.length
    ? result.resourceIds
    : rawPrimary;
  const primaryTopKeys = new Set(
    rawPrimary.map((id) => normalizeTopLevelArmResource(id)?.id.toLowerCase()).filter(Boolean),
  );
  const items = [];
  const seen = new Set();
  for (const candidate of [...rawPrimary, ...rawAll]) {
    const parsed = normalizeTopLevelArmResource(candidate);
    if (!parsed) continue;
    const k = parsed.id.toLowerCase();
    if (seen.has(k)) continue;
    seen.add(k);
    items.push({
      id: parsed.id,
      name: parsed.name,
      typeLabel: parsed.typeLabel,
      primary: primaryTopKeys.size ? primaryTopKeys.has(k) : false,
      url: azurePortalResourceUrl(parsed.id, tenantId),
    });
  }
  if (items.length && !items.some((item) => item.primary)) {
    const preferred = items.find((item) =>
      item.typeLabel === "Application Gateway" || item.typeLabel === "Load Balancer" || item.typeLabel === "Front Door",
    ) || items.at(-1);
    if (preferred) preferred.primary = true;
  }
  return items.sort((a, b) => Number(b.primary) - Number(a.primary));
}

const shortNetworkPath = (id) => {
  const parts = String(id || "").split("/");
  const vnetIdx = parts.findIndex((part) => part.toLowerCase() === "virtualnetworks");
  if (vnetIdx !== -1 && parts[vnetIdx + 1]) {
    const subIdx = parts.findIndex((part, idx) => idx > vnetIdx && part.toLowerCase() === "subnets");
    return subIdx !== -1 && parts[subIdx + 1]
      ? `${parts[vnetIdx + 1]} / ${parts[subIdx + 1]}`
      : parts[vnetIdx + 1];
  }
  return parts.at(-1) || String(id || "");
};

export const CLONE_NAME_MODES = ["prefix", "suffix", "sequence", "direct"];

const CLONE_RESOURCE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$/;
const CLONE_SUFFIX_RE = /^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,28}[A-Za-z0-9_])?$/;

export function nextSequenceToken(baseName = "") {
  const match = /^(.*[-_.])(\d+)$/.exec(String(baseName || "").trim());
  if (match) {
    const digits = match[2];
    const nextVal = String(BigInt(digits) + 1n);
    return nextVal.padStart(Math.max(digits.length, nextVal.length), "0").slice(-8);
  }
  return "02";
}

export function stepSequenceToken(rawToken = "", delta = 1) {
  const trimmed = String(rawToken || "").trim();
  const digits = /^\d+$/.test(trimmed) ? trimmed : "02";
  const width = trimmed ? digits.length : 2;
  const cur = Number.parseInt(digits, 10);
  const nextNum = Math.max(1, (Number.isFinite(cur) ? cur : 2) + delta);
  const nextStr = String(nextNum);
  return nextStr.padStart(Math.max(width, nextStr.length), "0").slice(0, 8);
}

export function applySequenceName(baseName, seqToken) {
  const base = String(baseName || "").trim();
  const seq = String(seqToken ?? "").trim();
  if (!base || !seq) return base;
  const match = /^(.*[-_.])(\d+)$/.exec(base);
  return match ? `${match[1]}${seq}` : `${base}-${seq}`;
}

export function deriveCompanionDirectName(compNode, primaryTargetName, primaryNode = null) {
  const compName = String(compNode?.name || "").trim();
  const nextPrimary = String(primaryTargetName || "").trim();
  if (!compName) return nextPrimary.slice(0, 80);
  if (!nextPrimary) return `${compName}-copy`.slice(0, 80);
  const origPrimary = String(primaryNode?.name || "").trim();
  if (origPrimary && compName.toLowerCase().includes(origPrimary.toLowerCase()) && key(compName) !== key(origPrimary)) {
    const idx = compName.toLowerCase().indexOf(origPrimary.toLowerCase());
    const replaced = `${compName.slice(0, idx)}${nextPrimary}${compName.slice(idx + origPrimary.length)}`;
    return replaced.slice(0, 80).replace(/[-_.]+$/g, "") || `${compName}-copy`.slice(0, 80);
  }
  const rType = String(compNode?.resourceType || compNode?.type || "").toLowerCase();
  let candidate = "";
  if (rType === "microsoft.network/publicipaddresses") {
    candidate = nextPrimary.toLowerCase().startsWith("pip-") ? `${nextPrimary}-ip` : `pip-${nextPrimary}`;
  } else if (rType.includes("firewallpolicies")) {
    candidate = nextPrimary.toLowerCase().startsWith("waf-") ? `${nextPrimary}-waf` : `waf-${nextPrimary}`;
  } else {
    candidate = `${compName}-${nextPrimary}`;
  }
  return candidate.slice(0, 80).replace(/[-_.]+$/g, "") || `${compName}-copy`.slice(0, 80);
}

export function resolveCloneTargetName(node, model = {}) {
  const baseName = String(node?.name || "").trim();
  if (!baseName) return "";
  const rType = String(node?.resourceType || node?.type || "").toLowerCase();
  const mode = CLONE_NAME_MODES.includes(model?.cloneNameMode) ? model.cloneNameMode : "prefix";
  if (mode !== "direct") {
    const custom = String(model?.smartNames?.[key(node.id || "")] || "").trim();
    if (custom) return custom;
  }
  if (mode === "direct") {
    const directVal = String(model?.directNames?.[key(node.id || "")] ?? "").trim();
    if (directVal) return directVal;
    return model?.targetGroup ? baseName : "";
  }
  let rawCandidate = baseName;
  if (mode === "suffix") {
    const suffix = String(model?.cloneSuffix ?? "").trim();
    rawCandidate = suffix ? `${baseName}-${suffix}` : baseName;
  } else if (mode === "sequence") {
    const seq = String(model?.cloneSequence ?? "").trim();
    rawCandidate = seq ? applySequenceName(baseName, seq) : baseName;
  } else {
    const prefix = String(model?.clonePrefix ?? "").trim();
    rawCandidate = prefix ? `${prefix}-${baseName}` : baseName;
  }
  if (rType === "microsoft.storage/storageaccounts" && rawCandidate !== baseName) {
    const alnum = rawCandidate.toLowerCase().replace(/[^a-z0-9]/g, "");
    return (alnum.length >= 3 ? alnum : `${alnum}sa01`).slice(0, 24);
  }
  if (rType === "microsoft.keyvault/vaults" && rawCandidate !== baseName && rawCandidate.length > 24) {
    return rawCandidate.replace(/-{2,}/g, "-").slice(0, 24).replace(/-+$/g, "");
  }
  return rawCandidate;
}

export function suggestDnsLabel(baseLabel, prefix = "", targetGroup = "") {
  const base = String(baseLabel || "").toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
  if (!base) return "";
  if (prefix) {
    return `${prefix.toLowerCase()}-${base}`.slice(0, 63).replace(/-+$/g, "") || "c0";
  }
  if (!targetGroup) return "";
  let groupPart = String(targetGroup).toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
  if (!groupPart || !/^[a-z]/.test(groupPart)) groupPart = `rg-${groupPart}`.replace(/-+$/g, "");
  const candidate = `${groupPart.slice(0, 24).replace(/-+$/g, "")}-${base}`.slice(0, 63).replace(/-+$/g, "");
  return candidate.length >= 2 ? candidate : `${candidate}0`;
}

function sanitizeDnsToken(raw = "") {
  return String(raw || "").toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/-+/g, "-").replace(/^-+|-+$/g, "");
}

function finalizeDnsCandidate(candidate, base) {
  let clean = sanitizeDnsToken(candidate);
  if (!clean) return "";
  if (!/^[a-z]/.test(clean)) clean = `d-${clean}`;
  clean = clean.slice(0, 63).replace(/-+$/g, "");
  if (clean.length < 2) clean = `${clean}0`;
  if (clean === base) {
    clean = `${clean.slice(0, 60).replace(/-+$/g, "")}-02`;
  }
  return clean;
}

export function suggestCloneDnsLabel(baseLabel, model = {}, resolvedTargetName = "", originalNodeName = "") {
  const base = sanitizeDnsToken(baseLabel);
  if (!base) return "";
  const nameMode = CLONE_NAME_MODES.includes(model?.cloneNameMode) ? model.cloneNameMode : "prefix";
  if (nameMode === "prefix") {
    return suggestDnsLabel(baseLabel, model?.clonePrefix || "", model?.targetGroup || "copy");
  }
  if (nameMode === "suffix") {
    const sfx = sanitizeDnsToken(model?.cloneSuffix || "");
    if (sfx) return finalizeDnsCandidate(`${base}-${sfx}`, base);
    return suggestDnsLabel(baseLabel, "", model?.targetGroup || "copy");
  }
  if (nameMode === "sequence") {
    const seq = sanitizeDnsToken(model?.cloneSequence || "");
    if (seq) {
      const seqReplaced = /^(.*-)(\d+)$/.exec(base);
      const next = seqReplaced ? `${seqReplaced[1]}${seq}` : `${base}-${seq}`;
      return finalizeDnsCandidate(next, base);
    }
    return suggestDnsLabel(baseLabel, "", model?.targetGroup || "copy");
  }
  const targetSlug = sanitizeDnsToken(resolvedTargetName);
  const origSlug = sanitizeDnsToken(originalNodeName);
  if (targetSlug && targetSlug !== origSlug) {
    const combined = `${base.slice(0, 30).replace(/-+$/g, "")}-${targetSlug.slice(-31).replace(/^-+/g, "")}`;
    return finalizeDnsCandidate(combined, base);
  }
  return suggestDnsLabel(baseLabel, "", model?.targetGroup || "copy");
}

function parseIpv4Int(ip) {
  const parts = String(ip || "").trim().split(".");
  if (parts.length !== 4 || parts.some((p) => !/^\d{1,3}$/.test(p) || Number(p) > 255)) return null;
  return (((Number(parts[0]) << 24) >>> 0) + (Number(parts[1]) << 16) + (Number(parts[2]) << 8) + Number(parts[3])) >>> 0;
}

function formatIpv4Int(num) {
  return `${(num >>> 24) & 255}.${(num >>> 16) & 255}.${(num >>> 8) & 255}.${num & 255}`;
}

export function ipInCidrs(ip, cidrs = []) {
  const addr = parseIpv4Int(ip);
  if (addr === null || !Array.isArray(cidrs) || !cidrs.length) return false;
  for (const rawCidr of cidrs) {
    const [addrStr, prefixStr] = String(rawCidr || "").trim().split("/");
    const baseIp = parseIpv4Int(addrStr);
    const prefix = Number(prefixStr);
    if (baseIp === null || !Number.isInteger(prefix) || prefix < 0 || prefix > 32) continue;
    const mask = prefix === 0 ? 0 : ((0xffffffff << (32 - prefix)) >>> 0);
    const netStart = (baseIp & mask) >>> 0;
    const netEnd = (netStart | (~mask >>> 0)) >>> 0;
    if (addr >= netStart && addr <= netEnd) {
      if (prefix <= 29 && (addr === netStart || addr === netEnd)) return false;
      return true;
    }
  }
  return false;
}

export function suggestSampleIp(cidrs = [], sampleIps = [], avoidIps = []) {
  const avoid = new Set(["168.63.129.16", ...(avoidIps || []).map((ip) => String(ip || "").trim().toLowerCase()).filter(Boolean)]);
  const candidateCidrs = [...(cidrs || [])];
  if (!candidateCidrs.length) {
    const firstV4 = (sampleIps || []).find((ip) => parseIpv4Int(ip) !== null);
    if (firstV4) candidateCidrs.push(`${firstV4}/24`);
  } else if (sampleIps?.length) {
    candidateCidrs.sort((a, b) => Number(sampleIps.some((ip) => ipInCidrs(ip, [b]))) - Number(sampleIps.some((ip) => ipInCidrs(ip, [a]))));
  }
  for (const rawCidr of candidateCidrs) {
    const [addrStr, prefixStr] = String(rawCidr || "").trim().split("/");
    const baseIp = parseIpv4Int(addrStr);
    const prefix = Number(prefixStr);
    if (baseIp === null || !Number.isInteger(prefix) || prefix < 8 || prefix > 32) continue;
    let effectivePrefix = prefix;
    let netStart = prefix === 0 ? 0 : (baseIp & ((0xffffffff << (32 - prefix)) >>> 0)) >>> 0;
    if (prefix < 24) {
      const matchedSample = (sampleIps || []).map(parseIpv4Int).find((n) => n !== null && ((n & ((0xffffffff << (32 - prefix)) >>> 0)) >>> 0) === netStart);
      effectivePrefix = 24;
      netStart = matchedSample !== undefined ? (matchedSample & 0xffffff00) >>> 0 : netStart;
    }
    const hostMask = effectivePrefix === 32 ? 0 : ((1 << (32 - effectivePrefix)) - 1) >>> 0;
    const netEnd = (netStart | hostMask) >>> 0;
    const firstUsable = (netStart + (effectivePrefix <= 29 ? 4 : 1)) >>> 0;
    const lastUsable = (netEnd - (effectivePrefix <= 30 ? 1 : 0)) >>> 0;
    if (firstUsable > lastUsable) continue;
    const preferredTop = Math.max(firstUsable, (netEnd - 5) >>> 0);
    for (let cur = preferredTop; cur >= firstUsable; cur--) {
      const cand = formatIpv4Int(cur);
      if (!avoid.has(cand)) return cand;
      if (cur === 0) break;
    }
    for (let cur = lastUsable; cur > preferredTop; cur--) {
      const cand = formatIpv4Int(cur);
      if (!avoid.has(cand)) return cand;
    }
  }
  return "";
}

export function bundleSelection(graph, roots, includeRelated, excluded = []) {
  const nodes = new Map(graph.nodes.map((node) => [key(node.id), node]));
  const selected = new Set(roots.map(key).filter((id) => nodes.has(id)));
  const skipped = new Set(excluded.map(key).filter((id) => !selected.has(id)));
  let changed = true;
  while (changed) {
    changed = false;
    for (const node of nodes.values()) {
      if (node.parentId && selected.has(key(node.parentId)) && !selected.has(key(node.id))) {
        selected.add(key(node.id)); changed = true;
      }
    }
    if (includeRelated) {
      for (const edge of graph.edges) {
        if (edge.relationClass === "shared-infra" || edge.kind === "shared-infra") continue;
        const targetNode = nodes.get(key(edge.to));
        if (targetNode?.externalOnly) continue;
        if (selected.has(key(edge.from)) && targetNode && !selected.has(key(edge.to))
          && !(edge.kind === "reference" && skipped.has(key(edge.to)))) {
          selected.add(key(edge.to)); changed = true;
        }
      }
    }
  }
  return graph.nodes.filter((node) => selected.has(key(node.id)));
}

// "이름 경로=값" 한 줄이 하나의 변경입니다. 이름은 자원 이름 또는 ID이고, 값은 JSON이면 JSON으로, 아니면 문자열로 읽습니다.
export function parseOverrides(text, nodes) {
  const result = [];
  for (const [index, raw] of String(text || "").split(/\r?\n/).entries()) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const match = /^(\S+)\s+([A-Za-z_][\w.[\]=-]*)\s*=\s*(.*)$/.exec(line);
    if (!match) throw new Error(`${index + 1}번째 줄: '자원이름 경로=값' 형식이어야 합니다.`);
    const found = nodes.filter((node) => key(node.id) === key(match[1]) || key(node.name) === key(match[1]));
    if (found.length !== 1) throw new Error(`${index + 1}번째 줄: '${match[1]}'에 해당하는 선택 자원이 ${found.length ? "여러 개" : "없"}습니다. 전체 ID를 쓰세요.`);
    let value = match[3];
    try { value = JSON.parse(value); } catch { /* 따옴표 없는 문자열 */ }
    result.push({ resourceId: found[0].id, path: match[2], value });
  }
  if (result.length > 100) throw new Error("변경 항목은 100줄까지입니다.");
  return result;
}

export function parseAgwBackendTargets(rawText, poolName = "backendPool") {
  const tokens = String(rawText ?? "")
    .split(/[,\r\n]+/)
    .map((item) => item.trim())
    .filter(Boolean);
  if (tokens.length > 100) throw new Error(`백엔드 풀 '${poolName}'의 대상 주소는 최대 100개까지 입력할 수 있습니다.`);
  return tokens.map((token) => {
    if (parseIpv4Int(token) !== null || (token.includes(":") && /^[0-9a-fA-F:]+$/.test(token))) {
      return { ipAddress: token };
    }
    if (/^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$/.test(token) && !/^\d+(?:\.\d+)*$/.test(token)) {
      return { fqdn: token };
    }
    throw new Error(`백엔드 풀 '${poolName}'의 대상 주소 '${token}' 형식이 올바르지 않습니다 (IP 주소 또는 FQDN).`);
  });
}

function collectActionInputs(model, graph, selected, subnetLookup = null) {
  const clone = model.mode === "clone";
  const manual = parseOverrides(model.overridesText, selected);
  if (!clone && manual.some((entry) => entry.path === "name")) {
    throw new Error("리소스 이름(name) 변경은 복제 모드에서만 사용할 수 있습니다.");
  }
  const manualKeys = new Set(manual.map((entry) => `${key(entry.resourceId)}::${entry.path}`));
  const overrides = [...manual];
  const smartNames = model.smartNames || {};
  const smartDns = model.smartDnsLabels || {};
  const smartIps = model.smartPrivateIps || {};
  const smartKv = model.smartKeyVaultCerts || {};
  const smartPoolIps = model.smartPoolIps || {};
  const smartAgwPools = model.smartAgwPools || {};
  const smartDynamic = model.smartDynamicOptions || {};
  const deferredMap = model.deferredPortal || {};
  const configuredCerts = model.configuredCerts || {};
  const rawBindings = model.referenceBindings || {};
  const deferredPortal = [];

  const allNodesById = new Map((graph.nodes || []).map((node) => [key(node.id), node]));
  const nodesById = new Map(selected.map((node) => [key(node.id), node]));
  const selectedIds = new Set(selected.map((node) => key(node.id)));
  for (const excludedId of model.excludedRelated || []) {
    const compKey = `companion:${key(excludedId)}`;
    if (deferredMap[compKey] && !selectedIds.has(key(excludedId))) {
      const compNode = allNodesById.get(key(excludedId));
      if (compNode) {
        deferredPortal.push({ resourceId: compNode.id, kind: "companion", target: compNode.name || "" });
      }
    }
  }
  const sharedEdges = (graph.edges || []).filter(
    (edge) => selectedIds.has(key(edge.from)) && !selectedIds.has(key(edge.to)) && edge.kind === "shared",
  );
  const desiredLoc = clone ? String(model.targetLocation || "").trim().toLowerCase().replace(/\s+/g, "") : "";
  const referenceBindings = [];
  const seenSources = new Set();
  for (const edge of sharedEdges) {
    const sourceId = edge.referenceId || edge.to;
    const sourceKey = key(sourceId);
    if (!sourceId || seenSources.has(sourceKey)) continue;
    seenSources.add(sourceKey);
    if (deferredMap[`net:${sourceKey}`] && !clone) {
      continue;
    }
    const targetId = String(rawBindings[sourceKey] || "").trim();
    if (clone) {
      const refSub = sourceKey.startsWith("/subscriptions/") ? sourceKey.split("/")[2] : "";
      const crossSubSubnet = Boolean(model.targetSubscription && refSub && key(model.targetSubscription) !== refSub && sourceKey.includes("/subnets/"));
      const fromLoc = String(nodesById.get(key(edge.from))?.location || "").toLowerCase().replace(/\s+/g, "");
      const crossLocSubnet = Boolean(desiredLoc && fromLoc && fromLoc !== "global" && desiredLoc !== fromLoc && sourceKey.includes("/subnets/"));
      if ((crossSubSubnet || crossLocSubnet) && (!targetId || key(targetId) === sourceKey)) {
        throw new Error(`다른 구독·리전으로 복제하려면 공유 서브넷(${shortNetworkPath(sourceId)})의 연결 대상을 선택하세요.`);
      }
    }
    if (targetId && key(targetId) !== sourceKey) {
      referenceBindings.push({ sourceId, targetId });
    }
  }

  const nameMode = CLONE_NAME_MODES.includes(model.cloneNameMode) ? model.cloneNameMode : "prefix";
  let hasBackendPools = false;
  let activeLbPools = 0;
  const placeholderIps = {};
  const seenTypeTargetNames = new Set();
  for (const node of selected) {
    if (node.parentId) continue;
    let resolvedTargetName = node.name;
    if (clone) {
      resolvedTargetName = resolveCloneTargetName(node, model);
      if (nameMode === "prefix") {
        const customName = String(smartNames[key(node.id)] || "").trim();
        if (customName && !manualKeys.has(`${key(node.id)}::name`)) {
          overrides.push({ resourceId: node.id, path: "name", value: customName });
          manualKeys.add(`${key(node.id)}::name`);
        }
      } else if (!manualKeys.has(`${key(node.id)}::name`)) {
        if (!resolvedTargetName) {
          throw new Error(`'${node.name}'의 새 리소스 이름을 입력하세요.`);
        }
        if (!CLONE_RESOURCE_NAME_RE.test(resolvedTargetName)) {
          throw new Error(`'${node.name}'의 복제 이름('${resolvedTargetName}')은 영문·숫자로 시작하는 1~80자(영문·숫자·_.-)여야 합니다.`);
        }
        if (!model.targetGroup && key(resolvedTargetName) === key(node.name)) {
          throw new Error(nameMode === "sequence"
            ? `원본과 같은 리소스 그룹에서는 '${node.name}'과 다른 일련 번호를 입력하세요.`
            : `원본과 같은 리소스 그룹에서는 '${node.name}'에 원본과 다른 새 이름을 입력하세요.`);
        }
        const typeNameKey = `${key(node.resourceType || "")}::${key(resolvedTargetName)}`;
        if (seenTypeTargetNames.has(typeNameKey)) {
          throw new Error(`복제 대상 이름이 서로 중복됩니다 ('${resolvedTargetName}').`);
        }
        seenTypeTargetNames.add(typeNameKey);
        if (resolvedTargetName !== node.name || !model.targetGroup) {
          overrides.push({ resourceId: node.id, path: "name", value: resolvedTargetName });
          manualKeys.add(`${key(node.id)}::name`);
        }
      }
    }
    const baseDns = node.cloneHints?.dnsLabel;
    if (baseDns) {
      const dnsItemKey = `dns:${key(node.id)}`;
      const dnsPath = "properties.dnsSettings.domainNameLabel";
      if (deferredMap[dnsItemKey] && model.mode !== "update") {
        deferredPortal.push({ resourceId: node.id, kind: "dns-label", target: "domainNameLabel" });
      } else {
        const customDns = String(smartDns[key(node.id)] || "").trim();
        const autoDns = clone && !customDns
          ? (nameMode === "prefix"
              ? (!model.clonePrefix && model.targetGroup ? suggestDnsLabel(baseDns, "", model.targetGroup) : "")
              : suggestCloneDnsLabel(baseDns, model, resolvedTargetName, node.name))
          : "";
        const chosenDns = customDns || autoDns;
        if (chosenDns && !manualKeys.has(`${key(node.id)}::${dnsPath}`)) {
          overrides.push({ resourceId: node.id, path: dnsPath, value: chosenDns });
          manualKeys.add(`${key(node.id)}::${dnsPath}`);
        }
      }
    }
    for (const fe of node.cloneHints?.staticFrontends || []) {
      const ipKey = `${key(node.id)}::${key(fe.name)}`;
      const ipItemKey = `ip:${ipKey}`;
      const colField = fe.collectionField || "frontendIPConfigurations";
      const ipPath = `properties.${colField}[name=${fe.name}].properties.privateIPAddress`;
      if (deferredMap[ipItemKey] && model.mode !== "update") {
        deferredPortal.push({ resourceId: node.id, kind: "private-ip", target: fe.name });
        continue;
      }
      const customIp = String(smartIps[ipKey] || "").trim();
      const subnetKey = key(fe.subnetId || "");
      const vnetKey = subnetKey.includes("/subnets/") ? subnetKey.split("/subnets/")[0] : "";
      const boundTarget = String(rawBindings[subnetKey] || (vnetKey ? rawBindings[vnetKey] : "") || "").trim();
      const sharedSameSubnet = Boolean(subnetKey) && (!boundTarget || key(boundTarget) === subnetKey);
      const targetCidrs = subnetLookup?.get(key(boundTarget || fe.subnetId || ""))?.sub?.addressPrefixes || [];
      const outOfBoundCidr = Boolean(boundTarget && targetCidrs.length && !ipInCidrs(fe.privateIPAddress, targetCidrs));
      if (customIp && !manualKeys.has(`${key(node.id)}::${ipPath}`)) {
        overrides.push({ resourceId: node.id, path: ipPath, value: customIp });
        manualKeys.add(`${key(node.id)}::${ipPath}`);
      } else if (clone && fe.requiresStatic && (sharedSameSubnet || outOfBoundCidr) && !manualKeys.has(`${key(node.id)}::${ipPath}`)) {
        throw new Error(outOfBoundCidr
          ? `${node.name}: 대상 서브넷(${targetCidrs.join(", ")}) 대역에 맞는 프런트엔드 '${fe.name}'의 새 정적 사설 IP를 입력하세요.`
          : `${node.name}: 원본(${fe.privateIPAddress})과 같은 서브넷을 공유하므로 프런트엔드 '${fe.name}'의 새 정적 사설 IP를 입력하세요.`);
      }
    }
    for (const certName of node.cloneHints?.pfxCertificates || []) {
      const kvKey = `${key(node.id)}::${key(certName)}`;
      const certItemKey = `cert:${kvKey}`;
      const kvPath = `properties.sslCertificates[name=${certName}].properties.keyVaultSecretId`;
      if (deferredMap[certItemKey]) {
        deferredPortal.push({ resourceId: node.id, kind: "ssl-cert", target: certName });
        continue;
      }
      const customKv = String(smartKv[kvKey] || "").trim();
      if (customKv && !manualKeys.has(`${key(node.id)}::${kvPath}`)) {
        overrides.push({ resourceId: node.id, path: kvPath, value: customKv });
        manualKeys.add(`${key(node.id)}::${kvPath}`);
      } else if (configuredCerts[kvKey] === true && !manualKeys.has(`${key(node.id)}::${kvPath}`)) {
        throw new Error(`${node.name}: SSL 인증서 '${certName}'의 Key Vault Secret URI를 입력하거나, 완료 후 포털에서 설정하려면 체크를 해제하세요.`);
      }
    }
    if (node.cloneHints?.backendPools?.length) {
      for (const pool of node.cloneHints.backendPools) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const poolItemKey = `lbpool:${pKey}`;
        if (deferredMap[poolItemKey]) {
          deferredPortal.push({ resourceId: node.id, kind: "lb-pool", target: pool.name });
          continue;
        }
        if (clone || model.mode === "create") {
          hasBackendPools = true;
          activeLbPools++;
          if ((model.backendPoolMode || "placeholder") === "placeholder") {
            const customPoolIp = String(smartPoolIps[pKey] || "").trim();
            if (customPoolIp) placeholderIps[pKey] = customPoolIp;
          }
        }
      }
    }
    for (const pool of node.cloneHints?.agwBackendPools || []) {
      const pKey = `${key(node.id)}::${key(pool.name)}`;
      const poolItemKey = `agwpool:${pKey}`;
      const agwPoolPath = `properties.backendAddressPools[name=${pool.name}].properties.backendAddresses`;
      if (deferredMap[poolItemKey]) {
        deferredPortal.push({ resourceId: node.id, kind: "agw-pool", target: pool.name });
        continue;
      }
      if (Object.hasOwn(smartAgwPools, pKey) && !manualKeys.has(`${key(node.id)}::${agwPoolPath}`)) {
        const parsedTargets = parseAgwBackendTargets(smartAgwPools[pKey], pool.name);
        const baselineJoined = (pool.targets || []).map((t) => String(t).trim()).filter(Boolean).join(", ");
        const currentJoined = parsedTargets.map((t) => t.ipAddress || t.fqdn).join(", ");
        if (currentJoined !== baselineJoined) {
          overrides.push({ resourceId: node.id, path: agwPoolPath, value: parsedTargets });
          manualKeys.add(`${key(node.id)}::${agwPoolPath}`);
        }
      }
    }
    if (clone && node.cloneHints?.aksNodeResourceGroup) {
      const aksItemKey = `aks-nrg:${key(node.id)}`;
      const nrgPath = "properties.nodeResourceGroup";
      if (!deferredMap[aksItemKey]) {
        const customNrg = String(model.smartAksNodeRgs?.[key(node.id)] || "").trim();
        if (customNrg && !manualKeys.has(`${key(node.id)}::${nrgPath}`)) {
          overrides.push({ resourceId: node.id, path: nrgPath, value: customNrg });
          manualKeys.add(`${key(node.id)}::${nrgPath}`);
        }
      }
    }
    if (model.mode === "update") {
      for (const gwSub of node.cloneHints?.gatewaySubnets || []) {
        const subItemKey = `subnet:${key(node.id)}::${key(gwSub.name)}`;
        if (deferredMap[subItemKey]) {
          deferredPortal.push({ resourceId: node.id, kind: "subnet-binding", target: gwSub.name });
        }
      }
    }
  }
  const dynamicOptions = Array.isArray(model.agentDynamicOptions) && model.agentDynamicOptions.length
    ? model.agentDynamicOptions
    : (Array.isArray(model.plan?.agentPlan?.discoveredOptions) ? model.plan.agentPlan.discoveredOptions : []);
  for (const opt of dynamicOptions) {
    if (!opt?.id || !opt?.resourceId || !opt?.path) continue;
    const targetNode = selected.find((n) => key(n.id) === key(opt.resourceId));
    if (!targetNode) continue;
    const itemKey = `dynopt:${opt.id}`;
    const defModeLow = String(opt.defaultMode || "").toLowerCase();
    const defaultDeferred = defModeLow.includes("portal") || defModeLow.includes("defer");
    const isDeferred = Object.hasOwn(deferredMap, itemKey)
      ? Boolean(deferredMap[itemKey])
      : defaultDeferred;
    if (isDeferred) {
      deferredPortal.push({ resourceId: targetNode.id, kind: "dynamic-option", target: opt.path });
      continue;
    }
    const rawVal = Object.hasOwn(smartDynamic, opt.id) ? smartDynamic[opt.id] : (opt.suggestedValue ?? "");
    const trimmed = String(rawVal ?? "").trim();
    const overrideKey = `${key(targetNode.id)}::${opt.path}`;
    if (!trimmed || manualKeys.has(overrideKey)) continue;
    let parsedValue = trimmed;
    if ((trimmed.startsWith("[") && trimmed.endsWith("]")) || (trimmed.startsWith("{") && trimmed.endsWith("}")) || trimmed === "true" || trimmed === "false") {
      try { parsedValue = JSON.parse(trimmed); } catch { parsedValue = trimmed; }
    }
    overrides.push({ resourceId: targetNode.id, path: opt.path, value: parsedValue });
    manualKeys.add(overrideKey);
  }
  return { overrides, referenceBindings, hasBackendPools, activeLbPools, placeholderIps, deferredPortal };
}

export function cloneScenarioInput(model) {
  if (model.mode !== "clone" || !model.cloneScenarioId) return null;
  const id = model.cloneScenarioId;
  if (id === "custom") {
    const prompt = String(model.cloneScenarioPrompt || "").trim();
    if (prompt.length < 10 || prompt.length > 4000) throw new Error("사용자 정의 복제 프롬프트를 10~4000자로 입력하세요.");
    return { id, prompt };
  }
  const inputs = model.cloneScenarioInputs || {};
  const readdress = (model.cloneScenarioCatalogs?.[0]?.scenarios || [])
    .find((scenario) => scenario.id === id)?.effects?.readdressVnet;
  if (readdress && !String(inputs.addressPrefix || "").trim()) throw new Error("VNet 복제에 사용할 새 CIDR 주소 대역을 입력하세요.");
  return { id, ...(readdress ? { inputs: { addressPrefix: String(inputs.addressPrefix).trim() } } : {}) };
}

export function bundleReviewInput(model, graph, subnetLookup = null) {
  if (!model.runId || model.runId === "current") throw new Error("복원 기준 백업을 먼저 선택하세요.");
  const selected = bundleSelection(graph, model.selected, model.includeRelated, model.excludedRelated);
  if (!selected.length || selected.length > 50) throw new Error("1~50개 자원을 선택하세요. 포함 자원도 한도에 포함합니다.");
  if (selected.some((node) => !node.restoreSupported)) throw new Error("차단된 복원 프로필이 선택에 포함돼 있습니다.");
  if (!["create", "update", "clone"].includes(model.mode)) throw new Error("생성·업데이트·복제를 선택하세요.");
  const nameMode = CLONE_NAME_MODES.includes(model.cloneNameMode) ? model.cloneNameMode : "prefix";
  if (model.mode === "clone") {
    if (model.targetSubscription && !model.targetGroup) throw new Error("복제할 대상 리소스 그룹을 선택하세요.");
    if (nameMode === "prefix") {
      const prefix = model.clonePrefix || "";
      if (!model.targetGroup && !prefix) throw new Error("대상 리소스 그룹을 고르지 않으면 복제 접두사가 필요합니다.");
      if (prefix && !/^[a-z][a-z0-9-]{1,19}$/.test(prefix)) throw new Error("복제 접두사는 소문자·숫자·하이픈 2~20자입니다.");
    } else if (nameMode === "suffix") {
      const suffix = String(model.cloneSuffix ?? "").trim();
      if (!model.targetGroup && !suffix) throw new Error("대상 리소스 그룹을 고르지 않으면 이름 접미사가 필요합니다.");
      if (suffix && !CLONE_SUFFIX_RE.test(suffix)) throw new Error("이름 접미사는 영문·숫자로 시작하고 끝나는 1~30자(영문·숫자·_.-)여야 합니다.");
    } else if (nameMode === "sequence") {
      const seq = String(model.cloneSequence ?? "").trim();
      if (!seq) throw new Error("복제 리소스에 붙일 일련 번호(예: 02, 001)를 입력하세요.");
      if (!/^\d{1,8}$/.test(seq)) throw new Error("일련 번호는 숫자 1~8자리(예: 2, 02, 001)로 입력하세요.");
    }
  }
  const clone = model.mode === "clone";
  const scenario = cloneScenarioInput(model);
  const rawTicket = String(model.ticket ?? "").trim();
  const rawReason = String(model.reason ?? "").trim();
  if (rawTicket && (rawTicket.length < 3 || String(model.ticket).length > 80)) {
    throw new Error("티켓은 비워 두거나 3~80자로 입력하세요.");
  }
  if (rawReason && (rawReason.length < 5 || String(model.reason).length > 500)) {
    throw new Error("사유는 비워 두거나 5~500자로 입력하세요.");
  }
  if (model.ack === false) throw new Error("공유 자원·주소·업무 데이터는 복구하지 않는다는 경계를 확인하세요.");
  const ticket = rawTicket || (clone ? "CLONE" : "RESTORE");
  const reason = rawReason || (clone ? "콘솔 독립 설정 복제" : "콘솔 백업 형상 복원");
  const { overrides, referenceBindings, hasBackendPools, activeLbPools, placeholderIps, deferredPortal } = collectActionInputs(model, graph, selected, subnetLookup);
  const targetLocation = clone && String(model.targetLocation || "").trim() ? String(model.targetLocation).trim() : "";
  const effectivePoolMode = clone && hasBackendPools === false && deferredPortal.some((d) => d.kind === "lb-pool")
    ? "empty"
    : model.backendPoolMode;
  const poolMode = clone && effectivePoolMode && ["placeholder", "empty", "keep"].includes(effectivePoolMode)
    && ((hasBackendPools && activeLbPools > 0) || effectivePoolMode !== "placeholder")
    ? effectivePoolMode
    : "";
  return { runId: model.runId, resourceIds: model.selected.map((id) => graph.nodes.find((node) => key(node.id) === key(id))?.id).filter(Boolean),
    includeRelated: model.includeRelated, mode: model.mode, ticket,
    reason, acknowledgeExternal: true,
    ...(model.includeRelated && model.excludedRelated?.length ? { excludedRelated: model.excludedRelated } : {}),
    ...(overrides.length ? { overrides } : {}),
    ...(referenceBindings.length ? { referenceBindings } : {}),
    ...(targetLocation ? { targetLocation } : {}),
    ...(poolMode ? { backendPoolMode: poolMode } : {}),
    ...((clone || model.mode === "create") && Object.keys(placeholderIps).length ? { placeholderIps } : {}),
    ...(deferredPortal.length ? { deferredPortal } : {}),
    ...(model.mode === "update" && ["keep-current", "block"].includes(model.immutableConflict) ? { immutableConflict: model.immutableConflict } : {}),
    ...(model.failureContext && typeof model.failureContext === "object" ? { failureContext: model.failureContext } : {}),
    ...(scenario ? { cloneScenario: scenario } : {}),
    ...(clone && nameMode === "prefix" && model.clonePrefix ? { clonePrefix: model.clonePrefix } : {}),
    ...(clone && model.targetGroup ? { targetSubscriptionId: model.targetSubscription, targetResourceGroup: model.targetGroup } : {}) };
}

const CHANGE_LABELS = {
  overridden: "값 변경",
  renamed: "이름 변경",
  rebound: "대상 연결 변경",
  placeholder: "임시 샘플 값",
  "deferred-portal": "포털 후속 설정",
  dropped: "제외",
  dynamic: "동적 배정",
  "kept-current": "현재 값 유지",
};

const RELATION_ROLE_TEXT = {
  contained: "부모 내부 포함 · 자동 반영",
  exclusive: "1:1 전용 (RG 노출)",
  shareable: "공유 가능 (RG 노출)",
  "shared-infra": "기반 네트워크 · 조회 검증",
};

function dedupePlanAdjustments(plan) {
  const actions = plan?.actions || [];
  const poolActions = new Set(
    actions
      .filter((a) => a.resourceType === "microsoft.network/loadbalancers/backendaddresspools" || String(a.resourceId || "").toLowerCase().includes("/backendaddresspools/"))
      .flatMap((a) => [key(a.resourceId || ""), key(a.name || "")].filter(Boolean)),
  );
  return actions.flatMap((action) =>
    (action.adjustments || []).filter((item) => {
      const p = String(item.path || "");
      if (action.resourceType !== "microsoft.network/loadbalancers/backendaddresspools" && p.startsWith("properties.backendAddressPools[name=")) {
        const pname = p.split("[name=", 2)[1]?.split("]", 1)[0] || "";
        const childKey = action.resourceId ? `${key(action.resourceId)}/backendaddresspools/${key(pname)}` : key(pname);
        if (pname && (poolActions.has(childKey) || poolActions.has(key(pname)))) return false;
      }
      return true;
    }).map((item) => ({ name: action.name, ...item })),
  );
}

export function nonRestorableItems(plan) {
  return dedupePlanAdjustments(plan).filter(
    (item) => item.change === "dropped" || item.change === "kept-current" || item.change === "placeholder" || item.change === "deferred-portal",
  );
}

export function adjustmentList(plan) {
  const deduped = dedupePlanAdjustments(plan);
  const rows = [
    ...deduped.map((item) => `<tr title="${esc(item.reason)}">
      <td class="plan-col-resource"><strong>${esc(item.name)}</strong><small class="mono">${esc(item.path)}</small></td>
      <td class="plan-col-badge"><span class="relation-label ${item.change === "placeholder" || item.change === "deferred-portal" ? "placeholder" : ""}">${esc(CHANGE_LABELS[item.change] || item.change)}</span></td>
      <td class="plan-col-rationale">${esc(item.reason)}</td>
    </tr>`),
    ...(plan.actions || []).flatMap((action) => (action.warnings || []).map((text) => `<tr>
      <td class="plan-col-resource"><strong>${esc(action.name)}</strong></td>
      <td class="plan-col-badge"><span class="relation-label shared">주의</span></td>
      <td class="plan-col-rationale">${esc(text)}</td>
    </tr>`)),
  ];
  const skipped = nonRestorableItems(plan).length;
  const heading = skipped
    ? `복원·복제 시 달라지는 값`
    : "복원·복제 시 달라지는 값";
  const portalTodos = Array.isArray(plan.portalTodos) ? plan.portalTodos : [];
  const todoHtml = portalTodos.length
    ? `<div class="plan-subsection">
        <div class="plan-subsection-head">
          <div class="plan-subsection-title-group">
            <h3 class="plan-subsection-title">완료 후 Azure 포털 직접 설정 항목</h3>
            <span class="count-pill">${portalTodos.length}건</span>
          </div>
        </div>
        <ul class="plan-flat-list portal-todo-list">${portalTodos.map((todo) => `<li><strong>${esc(todo.resource)} · ${esc(todo.title)}</strong><small>${esc(todo.portalGuide)}</small></li>`).join("")}</ul>
      </div>`
    : "";
  const adjHtml = rows.length
    ? `<div class="plan-subsection">
        <div class="plan-subsection-head">
          <div class="plan-subsection-title-group">
            <h3 class="plan-subsection-title">${heading}</h3>
            <span class="count-pill">${skipped ? `자동 보정·제외·유지 ${skipped}건` : `${rows.length}건`}</span>
          </div>
        </div>
        <div class="table-scroll plan-table-wrap">
          <table class="plan-table adjustment-table" aria-label="${heading}">
            <thead>
              <tr>
                <th class="plan-col-resource">리소스 · 속성 경로</th>
                <th class="plan-col-badge">구분</th>
                <th class="plan-col-rationale">사유</th>
              </tr>
            </thead>
            <tbody>${rows.join("")}</tbody>
          </table>
        </div>
      </div>`
    : "";
  return `${todoHtml}${adjHtml}`;
}

function configItemCardHtml({
  itemKey,
  stepAnchor = "",
  sourceNodeKey = "",
  targetDisplay = "",
  title,
  subtitle = "",
  checked,
  deferredHint,
  bodyHtml,
  locked,
  span2 = false,
}) {
  const anchorHtml = stepAnchor
    ? `<span class="option-step-anchor">단계 ${esc(stepAnchor)}${targetDisplay ? ` · <b data-option-name-for="${esc(sourceNodeKey)}">${esc(targetDisplay)}</b>` : ""}</span>`
    : "";
  return `<div class="field config-item-card ${checked ? "is-active" : "is-deferred"} ${span2 ? "field-span-2" : ""}">
    <div class="config-item-head">
      <label class="check-label config-item-toggle">
        <input type="checkbox" data-defer-toggle="${esc(itemKey)}" ${checked ? "checked" : ""} ${locked}>
        <span class="config-item-title">${anchorHtml}<strong>${esc(title)}</strong>${!stepAnchor && subtitle ? `<small>${esc(subtitle)}</small>` : ""}</span>
      </label>
      <span class="side-badge ${checked ? "verified" : "unverified"}">${checked ? "설정 중 입력" : "완료 후 포털 설정"}</span>
    </div>
    ${checked ? `<div class="config-item-body">${bodyHtml}</div>` : `<p class="config-item-deferred-note">${esc(deferredHint)}</p>`}
  </div>`;
}

const jobLabel = (job) => job.recovery
  ? (job.recovery.choice === "undo" ? "되돌리기" : "이어서 진행")
  : (job.operationMode === "clone" ? "복제" : "복원");

export function jobProgressHtml(job, { time }) {
  if (!job || !["Queued", "Running"].includes(job.status)) return "";
  const steps = Array.isArray(job.steps) ? job.steps : [];
  const total = Number(job.totalCount) || steps.length || 1;
  const applied = Array.isArray(job.appliedResources) ? job.appliedResources.length : (Number(job.completedCount) || 0);
  const verified = Array.isArray(job.verifiedResources) ? job.verifiedResources.length : 0;
  const phaseWeights = { queued: 8, "safety-backup": 22, applying: 22 + Math.round((applied / total) * 58), "adapting-plan": 25 + Math.round((applied / total) * 55), verification: 80 + Math.round((verified / total) * 18), "persisting-audit": 99, complete: 100 };
  const pct = Math.min(99, Math.max(5, phaseWeights[job.phase] ?? 15));
  const phaseLabels = {
    queued: "서버 작업 대기열 등록됨",
    "safety-backup": "적용 전 현재 형상 안전 백업 및 무결성 확인 중",
    applying: `Azure ARM 형상 적용 및 프로비저닝 대기 중 (${applied}/${total}${job.currentResourceName ? ` · ${job.currentResourceName}` : ""})`,
    "adapting-plan": `단계 피드백 분석 및 작업 계획 실시간 수정 중 (${job.currentResourceName || "에이전트 보정"})`,
    verification: `적용 후 전체 형상 비교 검증 중 (${verified}/${total}${job.currentResourceName ? ` · ${job.currentResourceName}` : ""})`,
    "persisting-audit": "영속 작업 완료 기록 저장 중",
  };
  const stepStatusLabel = {
    pending: "대기",
    applying: "ARM 적용 중",
    applied: "적용됨 · 검증 대기",
    verifying: "사후 검증 중",
    succeeded: "검증 완료",
    failed: "실패",
  };
  const stepsHtml = steps.length
    ? `<ul class="job-step-list" aria-label="리소스별 백그라운드 진행 상태">${steps.map((s) => `<li class="job-step-item status-${esc(s.status || "pending")}"><span><strong>${esc(s.name || String(s.resourceId || "").split("/").at(-1))}</strong></span><span class="relation-label ${s.status === "succeeded" || s.status === "applied" ? "placeholder" : "shared"}">${esc(stepStatusLabel[s.status] || s.status)}</span></li>`).join("")}</ul>`
    : "";
  const agentExecutionHtml = job.agent
    ? renderAgentExecutionPipeline(job.agent, { esc, icon, formatTime: time })
    : stepsHtml;
  return `<section class="bundle-progress" role="status" aria-live="polite" aria-label="서버 백그라운드 실행 현황">
    <div class="bundle-progress-head">
      <div class="bundle-progress-title"><span class="spinner" aria-hidden="true"></span><strong>${esc(jobLabel(job))} 백그라운드 실행 중</strong></div>
      <span class="side-badge verified">서버 단독 수행 · 메뉴 이동 및 브라우저 종료 안전</span>
    </div>
    <progress class="job-progress-meter" value="${pct}" max="100">${pct}%</progress>
    <p class="bundle-progress-detail">${esc(phaseLabels[job.phase] || job.phase)} · 작업 ID <code>${esc(job.id)}</code>${job.safetyRunId ? ` · 안전 백업 <code>${esc(job.safetyRunId)}</code>` : ""}</p>
    ${agentExecutionHtml}
  </section>`;
}

export function jobResultHtml(result, { tenantId = "", heading = "", extraHtml = "" } = {}) {
  if (!result) return "";
  const skippedCount = Array.isArray(result.omittedOrKept) ? result.omittedOrKept.length : 0;
  const skippedText = skippedCount
    ? ` · 복원 불가/불변/포털 후속 ${skippedCount}개는 제외 또는 현재 값 유지`
    : "";
  const isClone = result.mode === "clone";
  const headingText = heading || (result.safetyRunId
    ? (isClone ? "복제 완료 · 사후 형상 비교 확인됨" : "복원 완료 · 안전 백업 및 사후 비교 확인됨")
    : "묶음 백업 완료");
  const portalItems = result.safetyRunId ? portalTargetLinks(result, result.tenantId || tenantId) : [];
  const portalTodos = Array.isArray(result.portalTodos) ? result.portalTodos : [];
  const portalTodoHtml = portalTodos.length
    ? `<div class="plan-subsection result-portal-todos"><div class="plan-subsection-head"><div class="plan-subsection-title-group"><h3 class="plan-subsection-title">Azure 포털 직접 설정 항목 (${portalTodos.length}건)</h3></div></div><ul class="plan-flat-list portal-todo-list">${portalTodos.map((todo) => `<li><strong>${esc(todo.resource)} · ${esc(todo.title)}</strong><small>${esc(todo.portalGuide)}</small></li>`).join("")}</ul></div>`
    : "";
  const agentResultHtml = result.agent ? renderAgentResultSummary(result.agent, { esc, icon }) : "";
  const portalHtml = portalItems.map((item) => item.primary
    ? `<a class="button primary small portal-link" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer" title="${esc(`${item.id} (새 탭에서 Azure 포털 열기)`)}">${icon("external")}Azure 포털에서 열기 · ${esc(item.name)}</a>`
    : `<a class="button small portal-link" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer" title="${esc(`${item.id} (새 탭에서 Azure 포털 열기)`)}">${icon("external")}${esc(item.name)} <span class="muted">(${esc(item.typeLabel)})</span></a>`).join("");
  return `<section class="bundle-result" aria-label="실행 완료 결과"><div class="bundle-result-head"><h2>${icon("check")}${headingText}</h2><code>${esc(result.safetyRunId || result.runId)}</code></div><span>안전 백업 / 작업 ID는 로그에서 추적${esc(skippedText)} · 서비스·주소·업무 데이터는 별도 검증</span>${agentResultHtml}${portalTodoHtml}${extraHtml}<div class="bundle-result-actions">${portalHtml}<button class="button small" type="button" data-bundle="logs">${icon("logs")}실행 로그</button></div></section>`;
}

export class BundlePanel {
  constructor(root, {
    api, state, model = null, timezone = "Asia/Seoul", run, startBackground = null, activeJob = null, refresh, onLogs,
    notify = null, writeLocked = null, embedded = false, intent = "",
    dialogElement = null, openDialog = null, closeDialog = null,
  }) {
    this.root = root; this.api = api; this.state = state; this.run = run; this.startBackground = startBackground;
    this.activeJob = activeJob; this.refresh = refresh;
    this.onLogs = onLogs; this.notify = notify; this.writeLocked = writeLocked;
    this.dialogElement = dialogElement; this.openDialog = openDialog; this.closeDialog = closeDialog;
    this.timezone = timezone; this.embedded = embedded; this.intent = intent;
    this.prefilledKeys = new Set();
    const defaults = {
      runId: "current", primaryResourceIds: [], selected: [], includeRelated: intent === "clone", excludedRelated: [], overridesText: "",
      targetLocation: "", backendPoolMode: "placeholder", smartNames: {}, directNames: {}, smartDnsLabels: {}, smartPrivateIps: {},
      smartPoolIps: {}, smartAgwPools: {}, smartKeyVaultCerts: {}, smartAksNodeRgs: {}, smartDynamicOptions: {}, agentDynamicOptions: [],
      deferredPortal: {}, configuredCerts: {},
      referenceBindings: {}, customBindingModes: {},
      immutableConflict: "keep-current", query: "",
      mode: intent === "clone" ? "clone" : "update", cloneNameMode: "prefix", clonePrefix: "copy", cloneSuffix: "copy", cloneSequence: "", targetSubscription: "", targetGroup: "",
      ticket: "", reason: "", ack: true, confirmGroup: "", approved: false,
      plan: null, result: null, error: "", busy: false,
      cloneScenarioId: "", cloneScenarioInputs: {}, cloneScenarioPrompt: "", cloneScenarioCatalogs: [],
    };
    this.model = model || {};
    for (const [name, value] of Object.entries(defaults)) if (!Object.hasOwn(this.model, name)) this.model[name] = value;
    if (this.embedded && (!Array.isArray(this.model.primaryResourceIds) || !this.model.primaryResourceIds.length) && Array.isArray(this.model.selected) && this.model.selected.length) {
      this.model.primaryResourceIds = [this.model.selected[0]];
    }
    if (this.intent === "clone") this.model.mode = "clone";
    else if (this.intent === "restore" && this.model.mode === "clone") this.model.mode = "update";
    this.generation = 0; this.alive = true; this.graph = null; this.diagnostics = null;
    this.preAnalyzing = false; this.agentAnalysis = null;
    this.controller = new AbortController();
    root.addEventListener("click", (event) => this.click(event).catch((error) => this.error(error)), { signal: this.controller.signal });
    root.addEventListener("change", (event) => this.change(event).catch((error) => this.error(error)), { signal: this.controller.signal });
    root.addEventListener("input", (event) => this.input(event), { signal: this.controller.signal });
    this.load();
  }

  isJobRunning() {
    return ["Queued", "Running"].includes(this.activeJob?.status);
  }

  setActiveJob(job) {
    const wasRunning = this.isJobRunning();
    this.activeJob = job && ["Queued", "Running"].includes(job.status) ? job : null;
    if (!this.alive || !this.graph) return;
    if (this.embedded && wasRunning !== this.isJobRunning()) {
      if (this.model.stepOverrides) delete this.model.stepOverrides;
      this.render();
      return;
    }
    const existing = this.root?.querySelector?.(".bundle-progress");
    const html = this.activeJobView();
    if (existing && html) {
      existing.outerHTML = html;
    } else if (existing && !html) {
      existing.remove();
    } else if (!existing && html) {
      const workspace = this.root?.querySelector?.("#restore-step-body-3") || this.root?.querySelector?.(".restore-plan-workspace") || this.root;
      workspace?.insertAdjacentHTML?.("afterbegin", html);
    }
    this.updateGates();
  }

  setJobOutcome(job) {
    this.activeJob = null;
    this.mutating = false;
    this.model.busy = false;
    if (job?.status === "Succeeded") {
      this.model.error = "";
      this.model.failedExecution = null;
      this.model.failureContext = null;
      this.model.result = job.result;
      if (job.action === "bundle-backup" && job.result?.runId) this.model.runId = job.result.runId;
      this.invalidate();
    } else if (job?.status === "Failed") {
      this.model.error = `${job.error || "작업 실패"}${job.safetyRunId ? ` · 안전 백업 ${job.safetyRunId}` : ""}`;
      if (job.action === "bundle-restore" || job.replanProposal) {
        const prop = job.replanProposal && typeof job.replanProposal === "object" ? job.replanProposal : {};
        this.model.failedExecution = {
          failedJobId: prop.failedJobId || job.id || "",
          failedStep: prop.failedStep || null,
          errorCode: prop.errorCode || job.errorCode || "",
          httpStatus: prop.httpStatus || 0,
          errorMessage: prop.errorMessage || job.error || "실행 중 오류가 발생했습니다.",
          liveSummary: prop.liveSummary || job.liveSituation?.summary || "",
          alreadyAppliedResourceIds: Array.isArray(prop.alreadyAppliedResourceIds)
            ? prop.alreadyAppliedResourceIds
            : (Array.isArray(job.appliedResources) ? job.appliedResources : []),
          failedTargetCreatedInAzure: Boolean(prop.failedTargetCreatedInAzure),
          suggestedClonePrefix: prop.suggestedClonePrefix || "",
          operatorGuidance: prop.operatorGuidance || "오류 상황과 현재 Azure 리소스 상태를 반영해 계획을 다시 수립하고 필요한 단계를 반복 수행할 수 있습니다.",
          learnReferences: Array.isArray(prop.learnReferences) ? prop.learnReferences : [],
          safetyRunId: job.safetyRunId || "",
        };
      }
      this.invalidate();
    }
    if (this.alive && this.graph) this.render();
  }

  resetContextInputs() {
    this.model.referenceBindings = {};
    this.model.customBindingModes = {};
    this.model.smartNames = {};
    this.model.directNames = {};
    this.model.smartPrivateIps = {};
    this.model.smartDnsLabels = {};
    this.model.smartPoolIps = {};
    this.model.smartAgwPools = {};
    this.model.smartKeyVaultCerts = {};
    this.model.smartAksNodeRgs = {};
    this.model.smartDynamicOptions = {};
    this.model.agentDynamicOptions = [];
    this.model.failedExecution = null;
    this.model.failureContext = null;
    this.model.deferredPortal = {};
    this.model.configuredCerts = {};
    this.model.cloneScenarioId = "";
    this.model.cloneScenarioInputs = {};
    this.model.cloneScenarioPrompt = "";
    this.model.cloneScenarioCatalogs = [];
    this.agentAnalysis = null;
    this.forceNextReplan = false;
    this.prefilledKeys?.clear();
    this.autoPrefilledIps?.clear();
    this.autoPrefilledDns?.clear();
    this.autoPrefilledPools?.clear();
    this.autoPrefilledAgwPools?.clear();
    this.autoPrefilledDirectNames?.clear();
  }

  async setPlanContext({ runId, resourceIds, intent, defaultRestoreMode = "update" }) {
    if (!this.alive || this.model.busy) return;
    const nextMode = intent === "clone" ? "clone" : defaultRestoreMode;
    const runChanged = Boolean(runId) && runId !== this.model.runId;
    const prevPrimary = Array.isArray(this.model.primaryResourceIds) && this.model.primaryResourceIds.length
      ? this.model.primaryResourceIds
      : this.model.selected;
    const selectionChanged = Array.isArray(resourceIds)
      && (
        JSON.stringify(resourceIds.map(key)) !== JSON.stringify((prevPrimary || []).map(key))
        || JSON.stringify(resourceIds.map(key)) !== JSON.stringify((this.model.selected || []).map(key))
      );
    const modeChanged = nextMode !== this.model.mode || intent !== this.intent;
    this.intent = intent;
    this.model.mode = nextMode;
    this.model.includeRelated = nextMode === "clone";
    if (nextMode !== "clone") this.model.excludedRelated = [];
    if (Array.isArray(resourceIds)) {
      this.model.primaryResourceIds = [...resourceIds];
      this.model.selected = [...resourceIds];
    }
    if (runId) this.model.runId = runId;
    if (runChanged || selectionChanged || modeChanged) {
      this.resetContextInputs();
    }
    if (runChanged || selectionChanged || modeChanged) {
      this.model.error = "";
      this.model.result = null;
      this.planStale = false;
      this.autoReviewDoneForKey = "";
      this.invalidate();
      this.planStale = false;
    }
    const hasLoaderApi = typeof this.api?.bundleAnalyze === "function"
      || typeof this.api?.bundle === "function"
      || typeof this.api?.relations === "function";
    if ((runChanged || selectionChanged || modeChanged || !this.graph) && hasLoaderApi) {
      await this.load();
    } else if (this.graph) {
      this.syncCloneConstraints();
      this.render();
    }
  }

  isCrossSubscription() {
    const current = this.targets?.currentSubscription || this.state?.workspace?.subscription || "";
    const chosen = this.model?.targetSubscription || "";
    return Boolean(chosen && current && key(chosen) !== key(current));
  }

  isCrossBoundary() {
    return this.isCrossSubscription() || Boolean(String(this.model?.targetLocation || "").trim());
  }

  syncCloneConstraints() {
    if (!this.graph) return;
    const m = this.model, graph = this.graph;
    const nodes = new Map(graph.nodes.map((node) => [key(node.id), node]));
    const directIds = new Set((m.selected || []).map(key));
    const baseChosen = bundleSelection(graph, m.selected || [], true, []);
    const baseIds = new Set(baseChosen.map((node) => key(node.id)));
    const relatedEdges = graph.edges.filter(
      (edge) => edge.kind === "reference" && baseIds.has(key(edge.from)) && nodes.has(key(edge.to)) && !directIds.has(key(edge.to)),
    );
    if (m.mode === "clone") {
      const cross = this.isCrossBoundary();
      const mandatoryIds = new Set(
        relatedEdges
          .filter((edge) => edge.relation === "required" || edge.relationClass === "exclusive" || cross)
          .map((edge) => key(edge.to)),
      );
      if (mandatoryIds.size) {
        m.includeRelated = true;
        m.excludedRelated = (m.excludedRelated || []).filter((id) => !mandatoryIds.has(key(id)));
      }
      return;
    }
    if (this.intent === "restore" && m.selected?.length === 1 && this.state?.current) {
      const rootObs = this.state.current[key(m.selected[0])];
      if (rootObs?.status === "missing") m.mode = "create";
      else if (rootObs?.status === "present") m.mode = "update";
    }
    if (this.state?.current && relatedEdges.length) {
      const missingRelated = relatedEdges
        .filter((edge) => this.state.current[key(edge.to)]?.status === "missing")
        .map((edge) => edge.to);
      if (missingRelated.length) {
        const missingKeys = new Set(missingRelated.map(key));
        if (!m.includeRelated) {
          m.includeRelated = true;
          const presentExtras = relatedEdges
            .filter((edge) => !missingKeys.has(key(edge.to)))
            .map((edge) => edge.to);
          m.excludedRelated = [...new Set([...(m.excludedRelated || []), ...presentExtras])];
        } else {
          m.excludedRelated = (m.excludedRelated || []).filter((id) => !missingKeys.has(key(id)));
        }
      }
    }
  }

  snapshot() { return this.model; }
  destroy() { this.alive = false; this.generation++; this.planEpoch = (this.planEpoch || 0) + 1; this.controller.abort(); if (!this.mutating) this.model.busy = false; }
  invalidate() {
    if (this.model.plan) this.planStale = true;
    this.planEpoch = (this.planEpoch || 0) + 1;
    this.autoReviewPending = false;
    this.model.plan = null;
    this.model.approved = false;
    this.model.confirmGroup = "";
  }
  hasStage4Output() {
    return Boolean(this.model?.plan || this.model?.result || this.isJobRunning());
  }
  isStep3Expanded() {
    const ov = this.model?.stepOverrides;
    if (ov && Object.hasOwn(ov, 3)) return Boolean(ov[3]);
    return true;
  }
  currentAutoReviewKey() {
    const m = this.model || {};
    const branchSig = [
      m.targetSubscription || "",
      m.targetGroup || "",
      m.targetLocation || "",
      m.includeRelated !== false ? "1" : "0",
      (m.excludedRelated || []).map(key).sort().join(","),
      m.immutableConflict || "keep-current",
      m.cloneScenarioId || "",
      JSON.stringify(m.cloneScenarioInputs || {}),
      m.cloneScenarioPrompt || "",
    ].join("|");
    return `${m.runId || ""}::${m.mode || ""}::${(m.selected || []).map(key).sort().join(",")}::${branchSig}`;
  }

  applyAgentAnalysis(analysis) {
    if (!analysis || typeof analysis !== "object") return;
    this.agentAnalysis = analysis;
    const discovered = Array.isArray(analysis.discoveredOptions) ? analysis.discoveredOptions : [];
    this.model.agentDynamicOptions = discovered;
    this.model.smartDynamicOptions ||= {};
    this.model.deferredPortal ||= {};
    for (const opt of discovered) {
      if (!opt?.id) continue;
      const itemKey = `dynopt:${opt.id}`;
      const defModeLow = String(opt.defaultMode || "").toLowerCase();
      const defaultDeferred = defModeLow.includes("portal") || defModeLow.includes("defer");
      if (!Object.hasOwn(this.model.deferredPortal, itemKey) && defaultDeferred) {
        this.model.deferredPortal[itemKey] = true;
      }
      if (!Object.hasOwn(this.model.smartDynamicOptions, opt.id) && opt.suggestedValue !== undefined && opt.suggestedValue !== null) {
        this.model.smartDynamicOptions[opt.id] = String(opt.suggestedValue);
      }
    }
  }

  renderPreAnalysisWaitingHtml(isReplan = false) {
    const isClone = this.intent === "clone" || this.model?.mode === "clone";
    const actionWord = isClone ? "복제" : "복원";
    const targetCount = Array.isArray(this.model?.selected) && this.model.selected.length ? this.model.selected.length : 1;
    const titleText = isReplan
      ? `AI 에이전트가 오류 상황과 현재 Azure 상태를 반영해 ${actionWord} 계획을 다시 수립하고 있습니다`
      : `AI 에이전트가 ${actionWord} 대상 리소스를 분석하고 있습니다`;
    const descText = isReplan
      ? `직전 실행 오류 원인과 실시간 Azure 리소스 상태(선행 완료 리소스·충돌 여부)를 반영하여 보정된 ${actionWord} 계획과 맞춤 옵션을 재구성하고 있습니다. 잠시만 기다려 주세요.`
      : `선택한 리소스(${targetCount}개 기준)의 백업 형상·실시간 Azure 상태·종속 관계를 분석하여 사용자 입력 옵션과 ${actionWord} 계획을 수립하고 있습니다. 완료되면 계획 및 옵션 섹션이 표시되니 잠시만 기다려 주세요.`;
    return `<section class="panel agent-preanalysis-wait" id="agent-preanalysis-wait" role="status" aria-live="polite" aria-busy="true" aria-label="AI 에이전트 ${actionWord} 사전 분석 대기 안내">
      <div class="agent-wait-head">
        <span class="spinner agent-wait-spinner" aria-hidden="true"></span>
        <div class="agent-wait-copy">
          <div class="agent-wait-title-row">
            <h2 class="agent-wait-title">${esc(titleText)}</h2>
            <span class="side-badge step-current">${isReplan ? "AI 재수립 중" : "AI 분석 중"}</span>
          </div>
          <p class="agent-wait-desc">${esc(descText)}</p>
        </div>
      </div>
      <ol class="agent-wait-stages" aria-label="AI 에이전트 사전 분석 절차">
        <li class="agent-wait-stage is-active"><span class="agent-step-num">1</span><span>${isReplan ? "오류 원인 · 실시간 Azure 상태 추가 확인" : "백업 · 실시간 형상 및 API 스키마 대조"}</span></li>
        <li class="agent-wait-stage"><span class="agent-step-num">2</span><span>${isReplan ? "선행 완료 리소스 보존 · 충돌 옵션 보정" : "필수 · 포털 후속 맞춤 옵션 도출"}</span></li>
        <li class="agent-wait-stage"><span class="agent-step-num">3</span><span>위상 순서 실행 계획 수립 및 검증</span></li>
      </ol>
    </section>`;
  }

  async loadTargetsBeforeReveal(version) {
    if (this.model.mode !== "clone" || typeof this.api?.restoreTargets !== "function") return;
    try {
      const data = await this.api.restoreTargets();
      if (!this.alive || version !== this.generation) return;
      const curSub = data.currentSubscription || "";
      this.targets = {
        loading: false,
        loaded: true,
        enabled: Boolean(data.enabled),
        currentSubscription: curSub,
        subscriptions: Array.isArray(data.subscriptions) ? data.subscriptions : [],
        groups: { ...(this.targets?.groups || {}), [curSub]: Array.isArray(data.resourceGroups) ? data.resourceGroups : [] },
        networks: { ...(this.targets?.networks || {}) },
        networkLoading: {},
        error: "",
      };
      if (this.targets.enabled && this.hasSharedNetworkEdges()) {
        const sid = this.targetSubscriptionId() || curSub;
        if (sid && !this.targets.networks[sid]) {
          const netData = await this.api.restoreTargets(sid, { networks: true });
          if (!this.alive || version !== this.generation) return;
          const rSid = netData.subscriptionId || sid;
          if (Array.isArray(netData.resourceGroups)) this.targets.groups[rSid] = netData.resourceGroups;
          this.targets.networks[rSid] = Array.isArray(netData.virtualNetworks) ? netData.virtualNetworks : [];
        }
      }
    } catch (error) {
      if (!this.alive || version !== this.generation) return;
      this.targets = {
        loading: false, loaded: false, enabled: false, currentSubscription: "",
        subscriptions: [], groups: {}, networks: {}, networkLoading: {},
        error: error instanceof Error ? error.message : "대상 구독·리소스 그룹 조회 실패",
      };
    }
  }

  maybeAutoReview() {
    if (!this.embedded || !this.alive || !this.graph || this.preAnalyzing) return;
    const m = this.model;
    if (!m || m.plan || m.result || m.busy || this.isJobRunning() || this.autoReviewPending) return;
    if (m.mode === "clone" && m.cloneScenarioId === "custom") return;
    if (!m.runId || m.runId === "current" || typeof this.api?.bundleReview !== "function") return;
    if (m.mode === "clone" && typeof this.api?.restoreTargets === "function") {
      const t = this.targets;
      if (!t || (!t.loaded && !t.error) || t.loading) return;
      if (t.networkLoading && Object.values(t.networkLoading).some(Boolean)) return;
    }
    const contextKey = this.currentAutoReviewKey();
    if (this.autoReviewDoneForKey === contextKey) return;
    let payload;
    try {
      const { subnetLookup } = this.networkLookup();
      payload = bundleReviewInput(m, this.graph, subnetLookup);
    } catch {
      this.autoReviewDoneForKey = contextKey;
      return;
    }
    this.autoReviewDoneForKey = contextKey;
    this.autoReviewPending = true;
    const epoch = (this.planEpoch = (this.planEpoch || 0) + 1);
    Promise.resolve(this.api.bundleReview(payload)).then((plan) => {
      if (!this.alive || epoch !== this.planEpoch) return;
      this.autoReviewPending = false;
      this.planStale = false;
      this.model.plan = plan;
      if (plan?.agentPlan) this.applyAgentAnalysis(plan.agentPlan);
      this.render();
    }).catch((error) => {
      if (!this.alive || epoch !== this.planEpoch) return;
      this.autoReviewPending = false;
      if (m.cloneScenarioId) {
        this.model.error = error instanceof Error ? error.message : "복제 시나리오 계획 검증 실패";
        this.notify?.({ key: "clone-scenario-plan", level: "error", message: this.model.error, details: error?.details || null });
      }
      if (this.alive) this.render();
    });
  }
  error(error) {
    if (!this.alive) return;
    this.model.error = error instanceof Error ? error.message : "응답을 확인하지 못했습니다.";
    if (this.alive) this.render();
  }
  time(value) {
    return value ? new Intl.DateTimeFormat("ko-KR", { timeZone: this.timezone, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(new Date(value)) : "미확인";
  }
  async load() {
    this.generation = (this.generation || 0) + 1;
    const version = this.generation;
    this.graph = null;
    const isEmbeddedPlanFlow = Boolean(
      this.embedded && this.model.runId && this.model.runId !== "current" && !this.isJobRunning() && !this.model.result,
    );
    if (!isEmbeddedPlanFlow) {
      this.preAnalyzing = false;
      if (this.root) {
        this.root.innerHTML = `<div class="operation-strip" role="status"><span class="spinner"></span>자원·포함 설정·ARM 참조를 읽고 있습니다.</div>`;
      }
      try {
        const graph = await (this.model.runId === "current" ? this.api.relations() : this.api.bundle(this.model.runId));
        if (!this.alive || version !== this.generation) return;
        if (!Array.isArray(graph.nodes) || !Array.isArray(graph.edges) || !Array.isArray(graph.addresses)) throw new Error("관계 데이터 형식이 올바르지 않습니다.");
        this.graph = graph;
        this.model.selected = this.model.selected.filter((id) => graph.nodes.some((node) => key(node.id) === key(id)));
        this.syncCloneConstraints();
        this.render();
      } catch (error) {
        if (!this.alive || version !== this.generation) return;
        this.model.error = error instanceof Error ? error.message : "관계 조회 실패";
        if (this.root) {
          this.root.innerHTML = `<div class="notice error" role="alert">${esc(this.model.error)}</div><button class="button" data-bundle="reload">다시 조회</button>`;
        }
      }
      return;
    }

    const actionWord = (this.intent === "clone" || this.model.mode === "clone") ? "복제" : "복원";
    const isReplanAfterFailure = Boolean(this.forceNextReplan || this.model.failureContext);
    const forceReplanFlag = Boolean(this.forceNextReplan);
    this.forceNextReplan = false;
    this.preAnalyzing = true;
    if (this.root) this.root.innerHTML = this.renderPreAnalysisWaitingHtml(isReplanAfterFailure);
    this.notify?.({
      key: "agent-preanalysis",
      level: "progress",
      message: isReplanAfterFailure
        ? `AI 에이전트가 실행 오류와 현재 Azure 상태를 반영해 ${actionWord} 계획을 다시 수립하고 있습니다. 잠시만 기다려 주세요.`
        : `AI 에이전트가 ${actionWord} 대상 리소스를 분석하고 맞춤 옵션과 계획을 수립하고 있습니다. 잠시만 기다려 주세요.`,
    });

    try {
      if (typeof this.api?.bundleAnalyze === "function") {
        const res = await this.api.bundleAnalyze({
          runId: this.model.runId,
          resourceIds: this.model.selected,
          intent: this.intent || (this.model.mode === "clone" ? "clone" : "restore"),
          clonePrefix: this.model.clonePrefix || "copy",
          ...(this.model.failureContext ? { failureContext: this.model.failureContext } : {}),
          ...(forceReplanFlag ? { forceReplan: true } : {}),
          ...(cloneScenarioInput(this.model) ? { cloneScenario: cloneScenarioInput(this.model) } : {}),
        });
        if (!this.alive || version !== this.generation) return;
        const graph = res?.graph;
        if (!graph || !Array.isArray(graph.nodes) || !Array.isArray(graph.edges) || !Array.isArray(graph.addresses)) {
          throw new Error("사전 분석 관계 데이터 형식이 올바르지 않습니다.");
        }
        this.graph = graph;
        this.model.cloneScenarioCatalogs = Array.isArray(res.cloneScenarioCatalogs) ? res.cloneScenarioCatalogs : [];
        this.model.selected = this.model.selected.filter((id) => graph.nodes.some((node) => key(node.id) === key(id)));
        if (["create", "update", "clone"].includes(res.resolvedMode)) {
          this.model.mode = res.resolvedMode;
        }
        // The analysis only knows the default names and location; a stopped clone keeps the ones already chosen.
        const keepInputs = isReplanAfterFailure && this.model.mode === "clone";
        if (!keepInputs) {
          if (typeof res.includeRelated === "boolean") this.model.includeRelated = res.includeRelated;
          if (Array.isArray(res.excludedRelated)) this.model.excludedRelated = [...res.excludedRelated];
        }
        if (res.targets && this.model.mode === "clone") {
          const curSub = res.targets.currentSubscription || "";
          const sid = this.targetSubscriptionId() || curSub;
          this.targets = {
            loading: false,
            loaded: true,
            enabled: Boolean(res.targets.enabled),
            currentSubscription: curSub,
            subscriptions: Array.isArray(res.targets.subscriptions) ? res.targets.subscriptions : [],
            groups: { ...(this.targets?.groups || {}), [sid]: Array.isArray(res.targets.resourceGroups) ? res.targets.resourceGroups : [] },
            networks: { ...(this.targets?.networks || {}), [sid]: Array.isArray(res.targets.virtualNetworks) ? res.targets.virtualNetworks : [] },
            networkLoading: {},
            error: "",
          };
        }
        if (res.prefilled && typeof res.prefilled === "object") {
          if (typeof res.prefilled.clonePrefix === "string" && res.prefilled.clonePrefix && this.model.mode === "clone") {
            this.model.clonePrefix = res.prefilled.clonePrefix;
          }
          if (res.prefilled.smartDnsLabels && typeof res.prefilled.smartDnsLabels === "object") {
            this.autoPrefilledDns ||= new Map();
            for (const [k, v] of Object.entries(res.prefilled.smartDnsLabels)) {
              if (!Object.hasOwn(this.model.smartDnsLabels, k)) {
                this.model.smartDnsLabels[k] = v;
                this.autoPrefilledDns.set(k, v);
              }
            }
          }
          if (res.prefilled.smartPrivateIps && typeof res.prefilled.smartPrivateIps === "object") {
            this.autoPrefilledIps ||= new Map();
            for (const [k, v] of Object.entries(res.prefilled.smartPrivateIps)) {
              if (!Object.hasOwn(this.model.smartPrivateIps, k)) {
                this.model.smartPrivateIps[k] = v;
                this.autoPrefilledIps.set(k, v);
              }
            }
          }
        }
        this.syncCloneConstraints();
        this.prefillSamples();
        this.applyAgentAnalysis(res.analysis || res.initialPlan?.agentPlan || null);
        let plan = res.initialPlan;
        if (keepInputs) {
          plan = null;
          this.autoReviewDoneForKey = this.currentAutoReviewKey();
          try {
            plan = await this.api.bundleReview(bundleReviewInput(this.model, this.graph, this.networkLookup().subnetLookup));
          } catch (error) {
            this.notify?.({ key: "bundle-replan", level: "error", message: error.message, details: error.details || null });
          }
          if (!this.alive || version !== this.generation) return;
        }
        if (plan) {
          this.model.plan = plan;
          this.planStale = false;
          this.autoReviewDoneForKey = this.currentAutoReviewKey();
        }
      } else {
        const graph = await this.api.bundle(this.model.runId);
        if (!this.alive || version !== this.generation) return;
        if (!Array.isArray(graph.nodes) || !Array.isArray(graph.edges) || !Array.isArray(graph.addresses)) {
          throw new Error("관계 데이터 형식이 올바르지 않습니다.");
        }
        this.graph = graph;
        this.model.selected = this.model.selected.filter((id) => graph.nodes.some((node) => key(node.id) === key(id)));
        this.syncCloneConstraints();
        await this.loadTargetsBeforeReveal(version);
        if (!this.alive || version !== this.generation) return;
        this.prefillSamples();
        if (typeof this.api?.bundleReview === "function") {
          let payload = null;
          try {
            const { subnetLookup } = this.networkLookup();
            payload = bundleReviewInput(this.model, this.graph, subnetLookup);
          } catch {
            payload = null;
          }
          if (payload) {
            const plan = await this.api.bundleReview(payload);
            if (!this.alive || version !== this.generation) return;
            if (plan) {
              this.model.plan = plan;
              this.planStale = false;
              this.applyAgentAnalysis(plan.agentPlan || null);
              this.autoReviewDoneForKey = this.currentAutoReviewKey();
            }
          }
        }
      }

      this.preAnalyzing = false;
      const stepCount = this.model.plan?.agentPlan?.steps?.length
        || this.model.plan?.actions?.length
        || this.orderedPlanNodes().length;
      this.notify?.({
        key: "agent-preanalysis",
        level: "info",
        ttl: 4500,
        message: `AI 에이전트 사전 분석 완료 · ${stepCount}단계 ${actionWord} 계획 및 맞춤 옵션이 준비되었습니다.`,
      });
      this.render();
      scrollRestoreSectionIntoView("#restore-step-3", this.root?.ownerDocument);
    } catch (error) {
      if (!this.alive || version !== this.generation) return;
      this.preAnalyzing = false;
      this.model.error = error instanceof Error ? error.message : "AI 에이전트 사전 분석 실패";
      this.notify?.({
        key: "agent-preanalysis",
        level: "error",
        message: `${actionWord} 대상 사전 분석 실패 · ${this.model.error}`,
        details: error?.details || null,
      });
      if (this.root) {
        this.root.innerHTML = `<section class="panel agent-preanalysis-wait is-error" id="agent-preanalysis-error" role="alert">
          <div class="agent-wait-head">
            <span class="agent-wait-icon is-error" aria-hidden="true">${icon("alert")}</span>
            <div class="agent-wait-copy">
              <h2 class="agent-wait-title">${actionWord} 대상 사전 분석을 완료하지 못했습니다</h2>
              <p class="agent-wait-desc">${esc(this.model.error)}</p>
            </div>
            <button type="button" class="button primary small" data-bundle="reload">${icon("refresh")}다시 분석</button>
          </div>
        </section>`;
      }
    }
  }

  hasSharedNetworkEdges() {
    const graph = this.graph;
    if (!graph || !Array.isArray(graph.edges)) return false;
    const chosen = bundleSelection(graph, this.model.selected || [], this.model.includeRelated, this.model.excludedRelated);
    if (chosen.some((node) => node.cloneHints?.backendPools?.length)) return true;
    const ids = new Set(chosen.map((node) => key(node.id)));
    return graph.edges.some((edge) => ids.has(key(edge.from)) && !ids.has(key(edge.to)) && edge.kind === "shared"
      && String(edge.referenceId || edge.to).toLowerCase().includes("/microsoft.network/virtualnetworks/"));
  }

  networkLookup() {
    const sid = this.targetSubscriptionId();
    const vnets = this.targets?.networks?.[sid] || [];
    const subnetLookup = new Map();
    const vnetLookup = new Map();
    for (const vnet of vnets) {
      vnetLookup.set(key(vnet.id), vnet);
      for (const sub of vnet.subnets || []) subnetLookup.set(key(sub.id), { vnet, sub });
    }
    return { sid, vnets, subnetLookup, vnetLookup };
  }

  prefillSamples() {
    if (!this.graph || !Array.isArray(this.graph.nodes)) return;
    const m = this.model;
    this.prefilledKeys ||= new Set();
    this.autoPrefilledIps ||= new Map();
    this.autoPrefilledDns ||= new Map();
    this.autoPrefilledPools ||= new Map();
    this.autoPrefilledAgwPools ||= new Map();
    m.deferredPortal ||= {};
    m.configuredCerts ||= {};
    m.smartAgwPools ||= {};
    const chosen = bundleSelection(this.graph, m.selected || [], m.includeRelated, m.excludedRelated);
    for (const node of chosen) {
      if (node.parentId) continue;
      for (const certName of node.cloneHints?.pfxCertificates || []) {
        const kvKey = `${key(node.id)}::${key(certName)}`;
        const certItemKey = `cert:${kvKey}`;
        if (!Object.hasOwn(m.deferredPortal, certItemKey) && !Object.hasOwn(m.configuredCerts, kvKey)) {
          const hasKv = Boolean(String(m.smartKeyVaultCerts?.[kvKey] || "").trim());
          m.deferredPortal[certItemKey] = !hasKv;
          m.configuredCerts[kvKey] = hasKv;
        }
      }
      if (node.cloneHints?.aksNodeResourceGroup) {
        const aksItemKey = `aks-nrg:${key(node.id)}`;
        if (!Object.hasOwn(m.deferredPortal, aksItemKey)) {
          m.deferredPortal[aksItemKey] = !Boolean(String(m.smartAksNodeRgs?.[key(node.id)] || "").trim());
        }
      }
      for (const pool of node.cloneHints?.agwBackendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const curTargets = m.smartAgwPools[pKey];
        if (curTargets === undefined || this.autoPrefilledAgwPools.get(pKey) === curTargets) {
          const baseline = (pool.targets || []).join(", ");
          m.smartAgwPools[pKey] = baseline;
          this.autoPrefilledAgwPools.set(pKey, baseline);
        }
      }
    }
    if (m.mode !== "clone") {
      for (const [ipKey, autoVal] of this.autoPrefilledIps.entries()) {
        if (m.smartPrivateIps?.[ipKey] === autoVal) {
          delete m.smartPrivateIps[ipKey];
          this.prefilledKeys.delete(`ip:${ipKey}`);
        }
      }
      this.autoPrefilledIps.clear();
      for (const [dnsKey, autoVal] of this.autoPrefilledDns.entries()) {
        if (m.smartDnsLabels?.[dnsKey] === autoVal) {
          delete m.smartDnsLabels[dnsKey];
        }
      }
      this.autoPrefilledDns.clear();
      if (m.mode === "create") {
        for (const node of chosen) {
          if (node.parentId) continue;
          for (const pool of node.cloneHints?.backendPools || []) {
            const pKey = `${key(node.id)}::${key(pool.name)}`;
            if (m.smartPoolIps?.[pKey] === undefined && (pool.sampleIps?.length || pool.suggestedPlaceholderIp)) {
              const initVal = (pool.sampleIps || []).join(", ") || pool.suggestedPlaceholderIp || "";
              m.smartPoolIps ||= {};
              m.smartPoolIps[pKey] = initVal;
              this.autoPrefilledPools.set(pKey, initVal);
            }
          }
        }
      }
      return;
    }
    const { subnetLookup, vnetLookup } = this.networkLookup();
    const bindings = m.referenceBindings || {};
    this.autoPrefilledDirectNames ||= new Map();
    m.smartPrivateIps ||= {};
    m.smartDnsLabels ||= {};
    m.smartPoolIps ||= {};
    m.directNames ||= {};
    const directIds = new Set((m.selected || []).map(key));
    const topChosen = chosen.filter((node) => !node.parentId);
    const primaryNode = topChosen.find((node) => directIds.has(key(node.id))) || topChosen[0] || null;
    if (m.cloneNameMode === "sequence" && !m.cloneSequence && primaryNode) {
      m.cloneSequence = nextSequenceToken(primaryNode.name);
    }
    if (m.cloneNameMode === "direct") {
      for (const node of topChosen) {
        if (!directIds.has(key(node.id))) continue;
        const nKey = key(node.id);
        if (m.directNames[nKey] === undefined) {
          m.directNames[nKey] = `${node.name}-copy`.slice(0, 80);
        }
      }
      const primaryTarget = primaryNode ? (m.directNames[key(primaryNode.id)] || `${primaryNode.name}-copy`) : "";
      for (const node of topChosen) {
        if (directIds.has(key(node.id))) continue;
        const nKey = key(node.id);
        const curDirect = m.directNames[nKey];
        if (curDirect === undefined || this.autoPrefilledDirectNames.get(nKey) === curDirect) {
          const nextComp = deriveCompanionDirectName(node, primaryTarget, primaryNode);
          m.directNames[nKey] = nextComp;
          this.autoPrefilledDirectNames.set(nKey, nextComp);
        }
      }
    }
    for (const node of chosen) {
      if (node.parentId) continue;
      if (node.cloneHints?.dnsLabel) {
        const dKey = key(node.id);
        const curDns = m.smartDnsLabels[dKey];
        const suggestedDns = suggestCloneDnsLabel(node.cloneHints.dnsLabel, m, resolveCloneTargetName(node, m), node.name);
        if (curDns === undefined || this.autoPrefilledDns.get(dKey) === curDns) {
          if (suggestedDns) {
            m.smartDnsLabels[dKey] = suggestedDns;
            this.autoPrefilledDns.set(dKey, suggestedDns);
          }
        } else if (curDns === suggestedDns && !this.autoPrefilledDns.has(dKey)) {
          this.autoPrefilledDns.set(dKey, curDns);
        }
      }
      for (const fe of node.cloneHints?.staticFrontends || []) {
        const ipKey = `${key(node.id)}::${key(fe.name)}`;
        const subLow = key(fe.subnetId || "");
        const boundSub = String(bindings[subLow] || "").trim();
        const sameSubnet = Boolean(subLow) && (!boundSub || key(boundSub) === subLow);
        const cidrs = subnetLookup.get(key(boundSub || fe.subnetId || ""))?.sub?.addressPrefixes || [];
        const outOfCidr = Boolean(boundSub && cidrs.length && !ipInCidrs(fe.privateIPAddress, cidrs));
        const needsNewIp = fe.requiresStatic && (sameSubnet || outOfCidr);
        const curIp = m.smartPrivateIps[ipKey];
        if (needsNewIp && (curIp === undefined || this.autoPrefilledIps.get(ipKey) === curIp)) {
          const avoid = sameSubnet ? [fe.privateIPAddress] : [];
          const sampleIp = suggestSampleIp(cidrs, [fe.privateIPAddress], avoid) || fe.suggestedPrivateIp || "";
          if (sampleIp) {
            m.smartPrivateIps[ipKey] = sampleIp;
            this.prefilledKeys.add(`ip:${ipKey}`);
            this.autoPrefilledIps.set(ipKey, sampleIp);
          }
        } else if (!needsNewIp && this.autoPrefilledIps.get(ipKey) === curIp) {
          delete m.smartPrivateIps[ipKey];
          this.prefilledKeys.delete(`ip:${ipKey}`);
          this.autoPrefilledIps.delete(ipKey);
        }
      }
      for (const pool of node.cloneHints?.backendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const curPool = m.smartPoolIps[pKey];
        if (curPool === undefined || this.autoPrefilledPools.get(pKey) === curPool) {
          const vnetLow = key(pool.vnetId || "");
          const boundVnet = String(bindings[vnetLow] || pool.vnetId || "");
          const vnetMeta = vnetLookup.get(key(boundVnet));
          const cidrs = (vnetMeta?.subnets || []).flatMap((s) => s.addressPrefixes || []);
          const sampleIp = suggestSampleIp(cidrs, pool.sampleIps || [], pool.sampleIps || []) || pool.suggestedPlaceholderIp || "";
          if (sampleIp) {
            m.smartPoolIps[pKey] = sampleIp;
            this.prefilledKeys.add(`pool:${pKey}`);
            this.autoPrefilledPools.set(pKey, sampleIp);
          }
        }
      }
    }
  }

  edgeRelationBadge(edge, included) {
    if (edge.kind === "contained") return { text: "부모 내부 포함", cls: "" };
    if (included) {
      const role = edge.relationClass === "exclusive" || edge.relation === "required" ? "전용 동반" : "연관 포함";
      return { text: role, cls: "" };
    }
    return { text: RELATION_ROLE_TEXT[edge.relationClass] || "공유 · 조회만", cls: "shared" };
  }

  relatedEdgeHint(edge, isClone) {
    const isExclusive = edge.relation === "required" || edge.relationClass === "exclusive";
    if (isExclusive) {
      return isClone ? "1:1 전용 리소스 (RG 노출) · 원본과 공유할 수 없어 자동으로 함께 복제" : "1:1 전용 리소스 (RG 노출) · 해제 시 기존 리소스 유지";
    }
    if (isClone && this.isCrossBoundary()) {
      return "공유 가능 리소스 (RG 노출) · 타 구독·리전 복제 시 함께 복제 필수";
    }
    return "공유 가능 리소스 (RG 노출) · 해제 시 기존 리소스를 공유 참조";
  }

  render() {
    if (!this.alive) return;
    if (this.embedded && this.preAnalyzing) {
      this.root.innerHTML = this.renderPreAnalysisWaitingHtml();
      return;
    }
    if (!this.graph) return;
    this.syncCloneConstraints();
    this.wantTargets();
    this.prefillSamples();
    if (this.embedded) {
      this.renderEmbedded();
      this.updateGates();
      this.maybeAutoReview();
      return;
    }
    const m = this.model, graph = this.graph;
    const isClone = m.mode === "clone";
    const cross = this.isCrossBoundary();
    const chosen = bundleSelection(graph, m.selected, m.includeRelated, m.excludedRelated);
    const ids = new Set(chosen.map((node) => key(node.id)));
    const nodes = new Map(graph.nodes.map((node) => [key(node.id), node]));
    const directIds = new Set(m.selected.map(key));
    const leftOut = new Set(m.excludedRelated.map(key));
    const baseChosen = bundleSelection(graph, m.selected, true, []);
    const baseIds = new Set(baseChosen.map((node) => key(node.id)));
    const relatedEdges = [...new Map(graph.edges
      .filter((edge) => edge.kind === "reference" && baseIds.has(key(edge.from)) && nodes.has(key(edge.to)) && !directIds.has(key(edge.to)))
      .map((edge) => [key(edge.to), edge])).values()];
    const hasMandatoryCloneRelated = isClone && relatedEdges.some(
      (edge) => edge.relation === "required" || edge.relationClass === "exclusive" || cross,
    );
    const optional = m.includeRelated ? relatedEdges : [];
    const omitted = chosen.flatMap((node) => (node.excluded || []).map((item) => ({ node, item })));
    const shown = [...graph.nodes].sort((a, b) => a.id.localeCompare(b.id)).filter((node) =>
      `${node.name} ${node.label} ${node.id} ${JSON.stringify(node.tags)}`.toLowerCase().includes(m.query.toLowerCase()));
    const edges = graph.edges.filter((edge) => ids.has(key(edge.from)));
    const addresses = graph.addresses.filter((address) => ids.has(key(address.from)));
    const locked = m.busy ? "disabled" : "";
    const saved = this.state.workspace.collectionMode === "scheduled-collector";
    const backups = this.state.runs.filter((run) => run.status === "Captured");
    const statuses = new Map((this.state.runs.find((run) => run.id === m.runId)?.snapshots || []).map((snapshot) => [key(snapshot.resourceId), snapshot.comparison?.status]));
    this.root.innerHTML = `
      <div class="workbench-controls">
        <label>기준<select id="bundle-source" ${locked}><option value="current">${saved ? "최근 수집본" : "현재 ARM"} · 백업 대상 선택</option>${backups.map((run) => `<option value="${esc(run.id)}" ${m.runId === run.id ? "selected" : ""}>${this.time(run.capturedAt)} · ${run.kind === "safety" ? "안전 · " : ""}${esc(run.label || run.kind)} · ${run.snapshots.length}개</option>`).join("")}</select></label>
        <label class="workbench-search">${icon("search")}<input id="bundle-query" type="search" aria-label="관계 자원 검색" placeholder="자원 · 종류 · 태그" value="${esc(m.query)}" ${locked}></label>
        <label class="check-label"><input id="bundle-related" type="checkbox" ${m.includeRelated ? "checked" : ""} ${locked || hasMandatoryCloneRelated ? "disabled" : ""}>연관 자원 추가</label>
        <button class="button small" data-bundle="reload" ${locked}>${icon("refresh")}다시 조회</button>
      </div>
      <div class="workbench-summary" role="status"><span>${icon("box")}직접 선택 <b>${m.selected.length}</b></span><span>${icon("layers")}포함·연관 추가 <b>${chosen.length - m.selected.length}</b></span><span>${icon("shield")}공유 참조 <b>${edges.filter((edge) => !ids.has(key(edge.to))).length}</b></span><span>${icon("globe")}주소 참조 <b>${addresses.length}</b></span><span class="muted">포함 자원 자동 포함 · 서버 계획이 최종 기준</span></div>
      ${m.error ? `<div class="notice error" role="alert">${icon("alert")}${esc(m.error)}</div>` : ""}
      <div class="resource-workbench">
        <section class="workbench-inventory" aria-label="단일 또는 묶음 자원 선택">
          <div class="workbench-section-title"><h2>자원 작업 목록</h2><span>${shown.length} / ${graph.nodes.length}</span><button class="text-button" data-bundle="clear" ${locked}>선택 해제</button></div>
          <div class="table-scroll"><table class="bundle-table"><thead><tr><th><span class="sr-only">선택</span></th><th>리소스 / 포함 관계</th><th>형상 / 현재</th><th><span class="sr-only">진단</span></th></tr></thead><tbody>${shown.map((node) => {
            const selected = ids.has(key(node.id)), direct = m.selected.some((id) => key(id) === key(node.id));
            const implied = selected && !direct;
            const observation = this.state.current[key(node.id)];
            const status = statuses.get(key(node.id));
            const health = backupHealth(this.state, node.id);
            const disabled = m.busy || !node.restoreSupported || implied;
            return `<tr class="${selected ? "bundle-chosen" : ""} backup-${health.status}" ${disabled ? "" : `data-bundle-row="${esc(node.id)}"`}><td><input type="checkbox" data-bundle-select="${esc(node.id)}" aria-label="${esc(node.name)} 선택" ${selected ? "checked" : ""} ${disabled ? "disabled" : ""} title="${esc(implied ? "부모·연관 선택에 포함됩니다. 상위 선택을 해제하세요." : node.blockedReason)}"></td><td><div class="bundle-resource-name ${node.parentId ? "contained-resource" : ""}">${icon(node.icon)}<strong title="${esc(node.id)}">${esc(node.name)}</strong>${node.parentId ? '<span class="relation-label">부모 내부 포함</span>' : ""}</div><small>${esc(node.label)}${node.tags?.customer ? ` · ${esc(node.tags.customer)}` : ""}</small>${!node.restoreSupported ? `<small class="blocked-profile" title="${esc(node.blockedReason)}">${icon("alert")}복원 차단 · ${esc(node.blockedReason)}</small>` : ""}</td><td><span>${observation?.status === "present" ? "현재 있음" : observation?.status === "missing" ? "부재 확인" : "현재 미확인"}</span><small title="${esc(health.lastSuccessAt)}">${relativeTime(health.lastSuccessAt)} · ${health.label}</small><small>${status ? status === "same" ? "형상 같음" : status === "unknown" ? "비교 미확인" : "형상 차이 있음" : saved ? "수집된 ARM 형상" : "현재 ARM 조회"}</small></td><td>${node.resourceType === "microsoft.network/applicationgateways" ? `<button class="icon-button" data-bundle="diagnose" data-id="${esc(node.id)}" title="현재 백엔드 health · WAF/접속 로그" aria-label="${esc(node.name)} 백엔드 health와 WAF 로그" ${m.busy || observation?.status !== "present" ? "disabled" : ""}>${icon("pulse")}</button>` : ""}</td></tr>`;
          }).join("")}</tbody></table></div>
        </section>
        <aside class="workbench-inspector" aria-label="관계 경계와 실행 계획">
          <div class="workbench-section-title"><h2>관계 / 복원 경계</h2><span>${chosen.length}개</span></div>
          ${chosen.length ? `<div class="bundle-node-strip" role="list">${chosen.map((node) => `<span class="bundle-node" role="listitem" tabindex="0" aria-label="${esc(node.label + " · " + node.name)}" title="${esc(node.name + " · " + node.id)}">${icon(node.icon)}<span class="bundle-node-name">${esc(node.name)}</span></span>`).join("")}</div>` : '<div class="workbench-empty">왼쪽에서 자원을 선택하세요.<br>단일 선택도 포함 설정은 함께 복원합니다.</div>'}
          ${optional.length ? `<fieldset class="related-choice"><legend>연관 리소스 · 동반 처리 범위</legend>${optional.map((edge) => {
            const mandatory = isClone && (edge.relation === "required" || edge.relationClass === "exclusive" || cross);
            const checked = mandatory || !leftOut.has(key(edge.to));
            return `<label class="check-label" title="${esc(edge.path)}"><input type="checkbox" data-bundle-related="${esc(edge.to)}" ${checked ? "checked" : ""} ${locked || mandatory ? "disabled" : ""}><strong>${esc(nodes.get(key(edge.to)).name)}</strong> <small>${esc(this.relatedEdgeHint(edge, isClone))}</small></label>`;
          }).join("")}</fieldset>` : ""}
          <ul class="relation-list">${edges.map((edge) => {
            const badge = this.edgeRelationBadge(edge, ids.has(key(edge.to)));
            return `<li title="${esc(edge.path + " · " + (edge.referenceId || edge.to))}"><span>${esc(nodes.get(key(edge.from))?.name)}</span>${icon("arrow")}<strong>${esc(nodes.get(key(edge.to))?.name || shortNetworkPath(edge.referenceId || edge.to))}</strong><span class="relation-label ${badge.cls}">${esc(badge.text)}</span></li>`;
          }).join("")}${omitted.map(({ node, item }) => `<li title="${esc(item.reason)}"><span>${esc(node.name)}</span>${icon("arrow")}<strong>${esc(item.kind === "peering" ? `피어링 ${item.name}` : item.kind === "members" ? `풀 ${item.name} 멤버 NIC ${item.count}개` : `서브넷 ${item.name} 연결 ${item.count}개`)}</strong><span class="relation-label shared">${item.kind === "peering" ? "피어링 · 제외" : item.kind === "members" ? "멤버 · 제외" : "연결 · 제외"}</span></li>`).join("")}${addresses.map((address) => `<li title="${esc(address.path)}"><span>${esc(nodes.get(key(address.from))?.name)}</span>${icon("arrow")}<strong>${esc(address.address)}</strong><span class="relation-label shared">주소 · 수동 검증</span></li>`).join("")}</ul>
          ${m.runId === "current" ? `<div class="workbench-footer"><button class="button primary" data-bundle="backup" ${m.busy || !chosen.length || chosen.some((node) => !node.restoreSupported) ? "disabled" : ""} title="${!chosen.length ? "먼저 왼쪽에서 자원을 선택하세요." : chosen.some((node) => !node.restoreSupported) ? "복원을 지원하지 않는 자원이 선택에 포함돼 있습니다." : ""}">${icon("layers")}선택 ${chosen.length}개 같은 시점 백업</button><small>같은 run에서 수집합니다. Azure 전체의 원자적 스냅샷은 아닙니다.</small></div>` : this.reviewForm(locked)}
        </aside>
      </div>
      ${this.resultView()}
      ${this.diagnostics ? this.diagnosticView() : ""}`;
    this.updateGates();
  }

  orderedPlanNodes() {
    const m = this.model;
    const clone = m.mode === "clone";
    const { chosen, relatedEdges, nodes } = this.relatedContext();
    if (!chosen.length) return [];
    const chosenSet = new Set(chosen.map((n) => key(n.id)));
    const directIds = new Set((m.selected || []).map(key));
    const edgeByTarget = new Map(relatedEdges.map((edge) => [key(edge.to), edge]));
    const leftOut = new Set((m.excludedRelated || []).map(key));
    const sharedOriginNames = relatedEdges
      .filter((edge) => !chosenSet.has(key(edge.to)) || leftOut.has(key(edge.to)))
      .map((edge) => nodes.get(key(edge.to))?.name)
      .filter(Boolean);

    const prereqs = new Map(chosen.map((n) => [key(n.id), new Set()]));
    for (const node of chosen) {
      if (node.parentId && chosenSet.has(key(node.parentId))) {
        prereqs.get(key(node.id))?.add(key(node.parentId));
      }
    }
    for (const edge of this.graph?.edges || []) {
      const fromKey = key(edge.from);
      const toKey = key(edge.to);
      if (!chosenSet.has(fromKey) || !chosenSet.has(toKey) || fromKey === toKey) continue;
      if (edge.kind === "reference" || edge.kind === "configuration" || edge.kind === "contained") {
        prereqs.get(fromKey)?.add(toKey);
      }
    }

    const tierRank = (node) => {
      if (node.parentId) return 3;
      const nKey = key(node.id);
      if (!directIds.has(nKey)) {
        const rel = edgeByTarget.get(nKey);
        return (rel?.relation === "required" || rel?.relationClass === "exclusive") ? 0 : 1;
      }
      return 2;
    };
    const remaining = [...chosen].sort(
      (a, b) => tierRank(a) - tierRank(b) || String(a.id).localeCompare(String(b.id), "en"),
    );
    const ordered = [];
    const placed = new Set();
    while (remaining.length) {
      let nextIdx = remaining.findIndex((node) => {
        const reqs = prereqs.get(key(node.id));
        return !reqs || [...reqs].every((r) => placed.has(r));
      });
      if (nextIdx === -1) nextIdx = 0;
      const [picked] = remaining.splice(nextIdx, 1);
      ordered.push(picked);
      placed.add(key(picked.id));
    }

    return ordered.map((node, idx) => {
      const nKey = key(node.id);
      const isChild = Boolean(node.parentId);
      const isPrimary = !isChild && directIds.has(nKey);
      const relEdge = edgeByTarget.get(nKey);
      const isExclusive = relEdge?.relation === "required" || relEdge?.relationClass === "exclusive";
      const parentNode = isChild ? nodes.get(key(node.parentId)) : null;
      let targetName = node.name;
      if (clone) {
        if (isChild && parentNode) {
          targetName = node.name;
        } else {
          targetName = resolveCloneTargetName(node, m) || "—";
        }
      }
      let roleText = "";
      let rationaleText = "";
      if (clone) {
        if (isChild) {
          roleText = "하위 포함 · 생성";
          rationaleText = `부모 리소스(${parentNode?.name || "상위"}) 생성 완료 후 하위 구성을 적용합니다.`;
        } else if (isPrimary) {
          roleText = "주 리소스 · 생성";
          const sharedSuffix = sharedOriginNames.length ? ` · 원본 공유 참조(${sharedOriginNames.join(", ")})` : "";
          rationaleText = ordered.some((o) => !o.parentId && !directIds.has(key(o.id)))
            ? `선행 동반 리소스 준비 후 새 리소스로 복제 생성합니다${sharedSuffix}.`
            : `백업 형상을 기반으로 새 리소스를 독립 생성합니다${sharedSuffix}.`;
        } else if (isExclusive) {
          roleText = "전용 동반 · 생성";
          rationaleText = "1:1 배타 결합 리소스이므로 주 리소스보다 먼저 동반 복제합니다.";
        } else {
          roleText = "연관 포함 · 생성";
          rationaleText = this.isCrossBoundary()
            ? "타 구독·리전 경계를 넘어 원본 공유가 불가하여 새 리소스로 선행 복제합니다."
            : "분기 선택에 따라 주 리소스가 연결할 새 연관 정책을 선행 복제합니다.";
        }
      } else {
        const obsStatus = this.state?.current?.[nKey]?.status;
        const willCreate = m.mode === "create" || obsStatus === "missing";
        if (isChild) {
          roleText = willCreate ? "하위 포함 · 생성" : "하위 포함 · 업데이트";
          rationaleText = `부모 리소스(${parentNode?.name || "상위"}) 반영 직후 하위 구성을 동기화합니다.`;
        } else if (isPrimary) {
          roleText = willCreate ? "부재 재생성" : "기존 설정 업데이트";
          rationaleText = willCreate
            ? "부재가 확인된 주 리소스를 백업 형상으로 원래 위치에 재생성합니다."
            : "현재 형상을 안전 백업으로 보관한 뒤 백업 시점 설정으로 복원합니다.";
        } else {
          roleText = willCreate ? "동반 재생성" : "동반 업데이트";
          rationaleText = "주 리소스가 참조하는 연관 리소스를 먼저 복원하여 참조 정합성을 맞춥니다.";
        }
      }
      return {
        step: idx + 1,
        node,
        nodeKey: nKey,
        isChild,
        isPrimary,
        parentNode,
        targetName,
        roleText,
        rationaleText,
      };
    });
  }

  unifiedStepSummaryInfo() {
    const m = this.model, plan = m.plan;
    const isClone = m.mode === "clone";
    const orderedSteps = this.orderedPlanNodes();
    const stepCount = plan ? plan.actions.length : orderedSteps.length;
    const deferredCount = Object.values(m.deferredPortal || {}).filter(Boolean).length;

    if (this.isJobRunning()) {
      const job = this.activeJob;
      const total = Number(job.totalCount) || (job.steps?.length || 1);
      const done = Array.isArray(job.appliedResources) ? job.appliedResources.length : (Number(job.completedCount) || 0);
      const summaryText = `서버 백그라운드 실행 중 (${done}/${total})`;
      return {
        state: "active",
        badgeText: "실행 중",
        badgeClass: "verified",
        summaryText,
        summaryHtml: `<strong>${esc(summaryText)}</strong>`,
      };
    }
    if (m.result) {
      const rCount = Array.isArray(m.result.resourceIds) ? m.result.resourceIds.length : stepCount;
      const summaryText = `${isClone ? "복제" : "복원"} 완료 · 리소스 ${rCount}개 반영됨`;
      return {
        state: "completed",
        badgeText: "실행 완료",
        badgeClass: "verified",
        summaryText,
        summaryHtml: `<strong>${esc(summaryText)}</strong>`,
      };
    }

    let scopeText = "";
    let branchText = "";
    if (isClone) {
      const { sourceRg, effectiveRegion, subLabel } = this.targetContextInfo();
      const rgLabel = m.targetGroup || sourceRg || "현재 RG";
      const locSuffix = effectiveRegion ? ` (${effectiveRegion})` : "";
      scopeText = `${this.isCrossSubscription() ? `${subLabel} / ` : ""}${rgLabel}${locSuffix}`;
      const nameMode = CLONE_NAME_MODES.includes(m.cloneNameMode) ? m.cloneNameMode : "prefix";
      branchText = nameMode === "suffix"
        ? `접미사 "${m.cloneSuffix || "원본 유지"}"`
        : nameMode === "sequence"
          ? `일련 번호 "${m.cloneSequence || "자동"}"`
          : nameMode === "direct"
            ? "이름 직접 지정"
            : `접두사 "${m.clonePrefix || "원본 유지"}"`;
    } else {
      scopeText = m.mode === "create" ? "부재 리소스 재생성" : "기존 설정 업데이트";
      branchText = deferredCount ? `포털 후속 ${deferredCount}건` : "안전 백업 후 적용";
    }

    if (plan) {
      const countLabel = `${plan.actions.length}단계 확정`;
      const expiryLabel = `유효 ${this.time(plan.expiresAt)}`;
      const summaryText = [countLabel, scopeText, branchText, expiryLabel].filter(Boolean).join(" · ");
      return {
        state: "active",
        badgeText: "계획 확정됨",
        badgeClass: "verified",
        summaryText,
        summaryHtml: `<strong>${esc(countLabel)}</strong><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(scopeText)}</span><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(expiryLabel)}</span>`,
      };
    }
    const countLabel = this.autoReviewPending
      ? "계획 검증 중"
      : this.planStale
        ? `${stepCount}단계 (옵션 변경됨)`
        : `예상 ${stepCount}단계`;
    const badgeText = this.autoReviewPending ? "검증 중" : this.planStale ? "재확정 필요" : "계획·옵션 구성";
    const summaryText = [countLabel, scopeText, branchText].filter(Boolean).join(" · ");
    return {
      state: "active",
      badgeText,
      badgeClass: "step-current",
      summaryText,
      summaryHtml: `<strong>${esc(countLabel)}</strong><span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(scopeText)}</span>${branchText ? `<span class="step-summary-sep" aria-hidden="true">·</span><span>${esc(branchText)}</span>` : ""}`,
    };
  }

  extraBundleContext() {
    const graph = this.graph;
    if (!graph || !Array.isArray(graph.nodes)) {
      return {
        primaryIds: [],
        primaryKeys: new Set(),
        candidateNodes: [],
        selectableCandidates: [],
        extraSelectedNodes: [],
      };
    }
    const m = this.model || {};
    const rawPrimary = Array.isArray(m.primaryResourceIds) && m.primaryResourceIds.length
      ? m.primaryResourceIds
      : (Array.isArray(m.selected) && m.selected.length ? [m.selected[0]] : []);
    const nodesByKey = new Map(graph.nodes.map((node) => [key(node.id), node]));
    const primaryIds = rawPrimary
      .map((id) => nodesByKey.get(key(id))?.id || id)
      .filter((id) => nodesByKey.has(key(id)));
    const primaryKeys = new Set(primaryIds.map(key));
    const primaryBase = primaryIds.length ? bundleSelection(graph, primaryIds, true, []) : [];
    const primaryBaseKeys = new Set(primaryBase.map((node) => key(node.id)));
    const primaryCompanionKeys = new Set(
      (graph.edges || [])
        .filter((edge) => edge.kind === "reference" && primaryBaseKeys.has(key(edge.from)) && nodesByKey.has(key(edge.to)) && !primaryKeys.has(key(edge.to)))
        .map((edge) => key(edge.to)),
    );
    const topNodes = [...graph.nodes]
      .filter((node) => !node.parentId)
      .sort((a, b) => String(a.name || a.id || "").localeCompare(String(b.name || b.id || ""), "en"));
    const candidateNodes = topNodes.filter(
      (node) => !primaryKeys.has(key(node.id)) && !primaryCompanionKeys.has(key(node.id)),
    );
    const selectableCandidates = candidateNodes.filter((node) => node.restoreSupported);
    const directSet = new Set((m.selected || []).map(key));
    const extraSelectedNodes = candidateNodes.filter((node) => directSet.has(key(node.id)));
    return { primaryIds, primaryKeys, candidateNodes, selectableCandidates, extraSelectedNodes };
  }

  extraBundleBarHtml(locked) {
    const { selectableCandidates, extraSelectedNodes } = this.extraBundleContext();
    if (!selectableCandidates.length && !extraSelectedNodes.length) return "";
    const segments = extraSelectedNodes.slice(0, 3).map((node) => ({
      icon: node.icon || "box",
      value: node.name,
      sub: node.label || "",
    }));
    const moreCount = Math.max(0, extraSelectedNodes.length - 3);
    const metaParts = [];
    if (extraSelectedNodes.length) {
      metaParts.push(`<span class="count-pill">추가 ${extraSelectedNodes.length}개${moreCount ? ` · 외 ${moreCount}개` : ""}</span>`);
      metaParts.push(`<button type="button" class="text-button" data-bundle="clear-extra-resources" ${locked}>초기화</button>`);
    }
    return pickerTriggerHtml({
      ariaLabel: "같은 백업 시점의 다른 리소스 함께 묶기",
      segments,
      emptyTitle: "추가로 선택된 다른 리소스 없음",
      emptyHint: `같은 백업 시점의 다른 리소스 ${selectableCandidates.length}개 중 선택 가능`,
      metaHtml: metaParts.join(""),
      buttonLabel: "묶을 리소스 선택",
      actionAttr: 'data-bundle="pick-extra-resources"',
      disabled: Boolean(locked),
    }, { esc, icon });
  }

  extraBundleBranchHtml(locked) {
    if (!this.embedded || !this.graph?.nodes) return "";
    const bar = this.extraBundleBarHtml(locked);
    if (!bar) return "";
    return `<div class="field field-span-2"><span class="field-label">함께 실행할 백업 리소스 범위 (선택)</span>${bar}</div>`;
  }

  shareableBranchFieldsHtml(locked) {
    const m = this.model;
    const { relatedEdges, nodes } = this.relatedContext();
    const leftOut = new Set((m.excludedRelated || []).map(key));
    const shareableEdges = relatedEdges.filter(
      (edge) => edge.relation !== "required" && edge.relationClass !== "exclusive",
    );
    if (!shareableEdges.length) return "";
    if (this.isCrossBoundary()) {
      const names = shareableEdges.map((edge) => nodes.get(key(edge.to))?.name || edge.to).join(", ");
      return `<div class="field field-span-2">
        <span class="field-label">연관 리소스 분기 · <strong>타 구독·리전 자동 동반 복제</strong></span>
        <p class="plan-draft-note">구독·리전 경계를 넘어 원본 공유가 불가하므로 연관 리소스(${esc(names)})를 선행 단계로 함께 복제 생성합니다.</p>
      </div>`;
    }
    return shareableEdges.map((edge) => {
      const rNode = nodes.get(key(edge.to));
      const sharedMode = !m.includeRelated || leftOut.has(key(edge.to));
      return `<div class="field field-span-2">
        <span class="field-label">연관 정책 분기 · <strong>${esc(rNode?.name || edge.to)}</strong> <small>(${esc(rNode?.label || "공유 가능 리소스")})</small></span>
        <div class="segmented-choices" role="group" aria-label="${esc(rNode?.name || edge.to)} 복제 분기 선택">
          <button type="button" class="segmented-choice ${!sharedMode ? "active" : ""}" data-shareable-choice="clone" data-shareable-id="${esc(edge.to)}" aria-pressed="${!sharedMode}" ${locked}>새 리소스로 함께 복제 (+1단계 추가)</button>
          <button type="button" class="segmented-choice ${sharedMode ? "active" : ""}" data-shareable-choice="share" data-shareable-id="${esc(edge.to)}" aria-pressed="${sharedMode}" ${locked}>원본 그대로 공유 (생성 생략)</button>
        </div>
        ${helpTipHtml("연관 정책 분기", sharedMode ? "새 정책 생성 단계를 생략하고 원본 정책 공유 참조를 유지합니다." : "실행 계획 선행 단계에서 새 정책 리소스를 함께 생성한 뒤 주 리소스에 연결합니다.")}
      </div>`;
    }).join("");
  }

  branchingSectionHtml(locked) {
    const m = this.model;
    const isClone = m.mode === "clone";
    const extraBundleHtml = this.extraBundleBranchHtml(locked);
    if (isClone) {
      const shareableHtml = this.shareableBranchFieldsHtml(locked);
      const branchExtras = [shareableHtml, extraBundleHtml].filter(Boolean).join("");
      const boundaryBadge = this.isCrossBoundary()
        ? `<span class="side-badge status-warning">타 구독·리전 경계 · 연관 정책 동반 생성</span>`
        : m.targetGroup
          ? `<span class="side-badge step-current">다른 리소스 그룹 · 원본 이름 허용</span>`
          : `<span class="count-pill">동일 리소스 그룹 · 새 이름 필수</span>`;
      return `<div class="plan-subsection plan-branch-section">
        <div class="plan-subsection-head">
          <div class="plan-subsection-title-group">
            <h3 class="plan-subsection-title">계획 분기 및 대상 환경</h3>
            ${boundaryBadge}
            ${helpTipHtml("계획 분기 및 대상 환경", "배포 경계·이름 규칙·공유 여부에 따라 실행 계획과 단계별 맞춤 옵션이 달라집니다.")}
          </div>
        </div>
        ${this.cloneScenarioSectionHtml(locked)}
        ${this.targetFields(locked, { includePrefix: true })}
        ${branchExtras ? `<div class="smart-clone-grid">${branchExtras}</div>` : ""}
      </div>`;
    }
    const restoreControls = this.restoreConfigControlsHtml(locked);
    if (!restoreControls && !extraBundleHtml) return "";
    const modeBadge = m.mode === "create"
      ? `<span class="side-badge status-warning">부재 리소스 재생성</span>`
      : `<span class="count-pill">기존 설정 업데이트</span>`;
    return `<div class="plan-subsection plan-branch-section">
      <div class="plan-subsection-head">
        <div class="plan-subsection-title-group">
          <h3 class="plan-subsection-title">복원 계획 분기 결정</h3>
          ${modeBadge}
        </div>
      </div>
      ${restoreControls}
      ${extraBundleHtml ? `<div class="smart-clone-grid">${extraBundleHtml}</div>` : ""}
    </div>`;
  }

  cloneScenarioSectionHtml(locked) {
    const m = this.model;
    if (m.mode !== "clone") return "";
    const catalogs = m.cloneScenarioCatalogs || [];
    if (!catalogs.length) return "";
    const choices = (catalogs[0].scenarios || []).filter((scenario) =>
      catalogs.every((catalog) => (catalog.scenarios || []).some((item) => item.id === scenario.id)));
    const selected = m.cloneScenarioId || "current-options";
    const rows = [...choices, {
      id: "custom", title: "사용자 정의 · 프롬프트로 계획 수립",
      description: "정의된 시나리오에 없는 목적·범위·연결 조건을 입력합니다. Foundry Agent가 허용된 구성 작업을 계획하고 서버가 검증합니다.",
    }].map((scenario) => `<div class="clone-scenario-choice">
      <label><input type="radio" name="clone-scenario" value="${esc(scenario.id)}" ${selected === scenario.id ? "checked" : ""} ${locked}>
      <strong>${esc(scenario.title)}</strong></label>
      ${scenario.description ? helpTipHtml(scenario.title, scenario.description) : ""}
    </div>`).join("");
    const chosen = choices.find((s) => s.id === selected);
    const inputHtml = selected === "custom"
      ? `<label class="field"><span class="field-label">복제 목적과 조건</span><textarea id="clone-scenario-prompt" rows="4" minlength="10" maxlength="4000" placeholder="예: 개발용 Spoke를 복제하고 운영 네트워크와 연결하지 마. NSG는 복제하고 DNS는 개발용으로 변경해줘." ${locked}>${esc(m.cloneScenarioPrompt || "")}</textarea><small class="field-hint">필수 입력이나 지원하지 않는 자동 작업이 있으면 실행을 차단합니다. 입력 중에는 에이전트를 호출하지 않습니다.</small></label>`
      : chosen?.effects?.readdressVnet
        ? `<label class="field"><span class="field-label">새 VNet 주소 대역 (CIDR)</span><input id="clone-scenario-prefix" type="text" value="${esc(m.cloneScenarioInputs?.addressPrefix || "")}" placeholder="예: 10.80.0.0/16" ${locked}><small class="field-hint">원본 단일 주소 공간과 같은 IP 버전·prefix 길이로 입력합니다. 서브넷 주소를 함께 변환하며 UDR·DNS·외부 연결은 별도 검토합니다.</small></label>`
        : "";
    const todos = chosen?.portalTodos || [];
    const role = catalogs.find((c) => c.observedRole)?.observedRole;
    const roleLabel = {
      "unknown": "백업에 피어링 정보 없음 · 현재 상태 확인 필요",
      "standalone": "백업 시점 피어링 없음",
      "spoke-candidate": "원격 게이트웨이 사용 · Spoke 후보",
      "hub-candidate": "게이트웨이 전이 허용 · Hub 후보",
      "connected": "백업 시점 피어링 있음 · Hub/Spoke 역할 확인 필요",
    }[role] || "";
    return `<fieldset class="clone-scenario-section">
      <legend class="plan-subsection-title">복제 시나리오</legend>
      ${roleLabel ? `<p class="field-hint">${esc(roleLabel)} · 백업 관측값이며 현재 연결 상태의 보장은 아닙니다.</p>` : ""}
      <div class="clone-scenario-choices">${rows}</div>
      ${inputHtml}
      ${todos.length ? `<div class="clone-scenario-followup"><strong>자동 실행하지 않는 후속 작업</strong><ul class="plan-flat-list">${todos.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></div>` : ""}
    </fieldset>`;
  }

  planStatusBadgeHtml() {
    const plan = this.model?.plan;
    if (plan) return "";
    if (this.autoReviewPending) {
      return `<span class="side-badge step-current">서버·에이전트 검증 중…</span>`;
    }
    if (this.planStale) {
      return `<span class="side-badge status-warning">옵션 변경됨 · 확정 전 미리보기</span>`;
    }
    return "";
  }

  unifiedPlanZoneHtml(locked, orderedSteps = null, optionNotesBySource = null, optionsByStepNum = null) {
    const m = this.model, plan = m.plan;
    const clone = m.mode === "clone";
    const steps = orderedSteps || this.orderedPlanNodes();
    const stepByNodeKey = new Map(steps.map((s) => [s.nodeKey, s]));
    const { relatedEdges, nodes } = this.relatedContext();
    const leftOut = new Set((m.excludedRelated || []).map(key));
    const skippedSharedNames = clone && !this.isCrossBoundary()
      ? relatedEdges
          .filter((e) => e.relation !== "required" && e.relationClass !== "exclusive" && (!m.includeRelated || leftOut.has(key(e.to))))
          .map((e) => nodes.get(key(e.to))?.name || e.to.split("/").at(-1))
      : [];

    const agentPlan = (plan?.agentPlan && typeof plan.agentPlan === "object")
      ? plan.agentPlan
      : (this.agentAnalysis && typeof this.agentAnalysis === "object" ? this.agentAnalysis : null);
    const hasAgentSteps = Boolean(plan?.agentPlan && Array.isArray(plan.agentPlan.steps) && plan.agentPlan.steps.length);
    const agentAnalysisBySrcKey = new Map(
      (Array.isArray(agentPlan?.steps) ? agentPlan.steps : [])
        .map((st) => [key(st.sourceResourceId || st.resourceId || ""), st]),
    );
    const actionByKey = new Map(
      (Array.isArray(plan?.actions) ? plan.actions : []).map((act) => [key(act.resourceId || ""), act]),
    );
    const showDest = Boolean(clone && plan?.target && (m.targetGroup || this.isCrossSubscription()));

    let ledgerRows = [];
    if (hasAgentSteps) {
      ledgerRows = agentPlan.steps.map((aStep, idx) => {
        const stepNum = Number(aStep.step) || (idx + 1);
        const act = actionByKey.get(key(aStep.resourceId || ""));
        const srcId = String(aStep.sourceResourceId || act?.sourceResourceId || "");
        const srcKey = key(srcId);
        const fallbackEntry = stepByNodeKey.get(srcKey);
        const srcName = fallbackEntry
          ? (fallbackEntry.isChild && fallbackEntry.parentNode ? `${fallbackEntry.parentNode.name} / ${fallbackEntry.node.name}` : fallbackEntry.node.name)
          : (srcId.split("/").at(-1) || "");
        const targetName = aStep.name || act?.name || fallbackEntry?.targetName || String(aStep.resourceId || "").split("/").at(-1);
        const opText = aStep.operation === "clone" || aStep.operation === "create-clone"
          ? "복제 생성"
          : (aStep.operation === "update" ? "업데이트" : "생성");
        const precond = Array.isArray(aStep.preconditions) && aStep.preconditions.length ? aStep.preconditions[0] : "";
        const optNote = optionNotesBySource instanceof Map ? optionNotesBySource.get(srcKey) : "";
        const checkText = [
          optNote || "",
          precond ? `사전 점검: ${precond}` : "",
          aStep.verification ? `검증: ${aStep.verification}` : "",
        ].filter(Boolean).join(" · ");
        return {
          step: stepNum,
          srcKey,
          titleId: aStep.resourceId || srcId,
          displayOrigin: srcName,
          targetName,
          isChild: Boolean(fallbackEntry?.isChild),
          typeText: aStep.label || aStep.resourceType || fallbackEntry?.node?.label || "",
          apiVersion: aStep.apiVersion || fallbackEntry?.node?.captureApiVersion || "",
          rationaleText: aStep.rationale || fallbackEntry?.rationaleText || "",
          checkText,
          opText,
          riskClass: aStep.risk === "medium" || aStep.risk === "high" ? "placeholder" : "",
        };
      });
    } else if (plan && Array.isArray(plan.actions) && plan.actions.length) {
      ledgerRows = plan.actions.map((act, idx) => {
        const stepNum = Number(act.step) || (idx + 1);
        const srcId = String(act.sourceResourceId || act.resourceId || "");
        const srcKey = key(srcId);
        const fallbackEntry = stepByNodeKey.get(srcKey);
        const cachedStep = agentAnalysisBySrcKey.get(srcKey);
        const srcName = fallbackEntry
          ? (fallbackEntry.isChild && fallbackEntry.parentNode ? `${fallbackEntry.parentNode.name} / ${fallbackEntry.node.name}` : fallbackEntry.node.name)
          : (srcId.split("/").at(-1) || act.name);
        const optNote = optionNotesBySource instanceof Map ? optionNotesBySource.get(srcKey) : "";
        const checkParts = [
          optNote || "",
          cachedStep?.verification ? `검증: ${cachedStep.verification}` : "",
        ].filter(Boolean).join(" · ");
        return {
          step: stepNum,
          srcKey,
          titleId: act.resourceId || srcId,
          displayOrigin: srcName,
          targetName: act.name,
          isChild: Boolean(fallbackEntry?.isChild),
          typeText: fallbackEntry?.node?.label || act.resourceType || "",
          apiVersion: act.apiVersion || cachedStep?.apiVersion || fallbackEntry?.node?.captureApiVersion || "",
          rationaleText: cachedStep?.rationale || fallbackEntry?.rationaleText || (act.wasPresent ? "백업 시점 형상으로 기존 설정을 업데이트합니다." : "지정된 대상 환경에 리소스를 생성합니다."),
          checkText: checkParts,
          opText: act.wasPresent ? "업데이트" : "생성",
          riskClass: cachedStep?.risk === "medium" || cachedStep?.risk === "high" ? "placeholder" : "",
        };
      });
    } else {
      ledgerRows = steps.map((entry) => {
        const { step, node, nodeKey, isChild, parentNode, targetName, roleText, rationaleText } = entry;
        const displayOrigin = isChild && parentNode ? `${parentNode.name} / ${node.name}` : node.name;
        const optNote = optionNotesBySource instanceof Map ? optionNotesBySource.get(nodeKey) : "";
        const cachedStep = agentAnalysisBySrcKey.get(nodeKey);
        return {
          step,
          srcKey: nodeKey,
          titleId: node.id,
          displayOrigin,
          targetName,
          isChild,
          typeText: node.label || node.resourceType || "",
          apiVersion: cachedStep?.apiVersion || node.captureApiVersion || "",
          rationaleText: cachedStep?.rationale || rationaleText,
          checkText: optNote || "",
          opText: roleText,
          riskClass: cachedStep?.risk === "medium" || cachedStep?.risk === "high" ? "placeholder" : "",
        };
      });
    }

    const recalled = Array.isArray(agentPlan?.recalledMemories) ? agentPlan.recalledMemories : [];
    const learnRefs = Array.isArray(agentPlan?.learnReferences)
      ? agentPlan.learnReferences.filter((r) => typeof r?.url === "string" && r.url.startsWith("https://learn.microsoft.com/"))
      : [];
    const memoryBtn = agentPlan
      ? `<a class="button small ghost" href="#admin">${icon("sliders")}절차 Runbook</a><button type="button" class="button small ghost" data-bundle="agent-memory">${icon("storage")}진화 메모리${recalled.length ? ` (${recalled.length})` : ""}</button>`
      : "";
    const skippedChip = skippedSharedNames.length
      ? `<span class="count-pill" title="분기에 따라 새 리소스 생성 단계를 생략하고 원본 리소스를 공유 참조합니다">원본 공유 유지: ${esc(skippedSharedNames.join(", "))}</span>`
      : "";
    const strategyHtml = (agentPlan?.strategy || agentPlan?.summary)
      ? helpTipHtml("실행 계획", agentPlan.strategy || agentPlan.summary)
      : "";
    const fallbackHtml = agentPlan?.fallbackReason
      ? `<p class="agent-fallback-note" role="note">${icon("info")}<span>Foundry 원격 호출 대신 로컬 적응형 계획 엔진으로 전환했습니다 (${esc(agentPlan.fallbackReason)}). 단계별 피드백 보정과 진화 메모리는 동일하게 동작합니다.</span></p>`
      : "";
    const recalledHtml = recalled.length
      ? `<details class="agent-memory-drawer">
          <summary>${icon("layers")}이전 실행에서 학습된 진화 메모리 ${recalled.length}건을 계획에 반영했습니다</summary>
          <ul class="agent-memory-list">
            ${recalled.map((mem) => `<li>
              <span class="relation-label placeholder">${esc(mem.kind || "")}</span>
              <strong>${esc(mem.resourceType || "")}</strong>
              <small>${esc(mem.summary || mem.reason || mem.apiVersion || mem.fieldPath || "")}</small>
            </li>`).join("")}
          </ul>
        </details>`
      : "";

    const learnDrawerHtml = learnRefs.length
      ? `<details class="agent-memory-drawer agent-learn-drawer">
          <summary>${icon("globe")}Microsoft Learn 공식 문서 ${learnRefs.length}건을 MCP로 조회해 계획에 반영했습니다</summary>
          <ul class="agent-memory-list">
            ${learnRefs.map((ref) => `<li>
              <a class="agent-learn-link" href="${esc(ref.url)}" target="_blank" rel="noopener noreferrer">${icon("external")}${esc(ref.title || ref.url)}</a>
              ${ref.snippet ? `<small>${esc(ref.snippet)}</small>` : ""}
            </li>`).join("")}
          </ul>
        </details>`
      : "";

    const ledgerHtml = ledgerRows.length
      ? `<div class="plan-ledger-wrap">
          <div class="plan-ledger-cols" aria-hidden="true">
            <span class="plan-col-step">순서</span>
            <span class="plan-col-resource">${clone ? "원본 → 대상 리소스 · 종류" : "대상 리소스 · 종류"}</span>
            <span class="plan-col-rationale">계획 근거 · 맞춤 옵션 연결</span>
            <span class="plan-col-op">작업</span>
          </div>
          <ol class="plan-step-ledger" aria-label="${clone ? "단계별 복제 실행 계획 및 맞춤 옵션" : "단계별 복원 실행 계획 및 맞춤 옵션"}">
            ${ledgerRows.map((row) => {
              const stepOpts = optionsByStepNum instanceof Map ? (optionsByStepNum.get(row.step) || []) : [];
              const previewAttr = row.srcKey ? ` data-preview-for="${esc(row.srcKey)}"` : "";
              const mappingHtml = clone && !row.isChild && row.displayOrigin && row.displayOrigin !== row.targetName
                ? `<span class="plan-item-mapping">${esc(row.displayOrigin)} ${icon("arrow")} <strong${previewAttr}>${esc(row.targetName)}</strong></span>`
                : `<span class="plan-item-mapping"><strong${previewAttr}>${esc(clone && !row.isChild ? row.targetName : row.displayOrigin)}</strong></span>`;
              const subTypeHtml = row.typeText
                ? `<small>${esc(row.typeText)}${row.apiVersion ? ` · API <code>${esc(row.apiVersion)}</code>` : ""}</small>`
                : "";
              const inlineOptsHtml = stepOpts.length
                ? `<div class="plan-ledger-options" role="group" aria-label="단계 ${row.step} 맞춤 옵션">
                    <div class="plan-option-list">${stepOpts.join("")}</div>
                  </div>`
                : "";
              return `<li class="plan-ledger-step ${stepOpts.length ? "has-options" : ""}" data-plan-step="${row.step}">
                <div class="plan-ledger-main" title="${esc(row.titleId || "")}">
                  <div class="plan-col-step"><span class="agent-step-num">${row.step}</span></div>
                  <div class="plan-col-resource">
                    <div class="agent-step-ident">${mappingHtml}${subTypeHtml}</div>
                  </div>
                  <div class="plan-col-rationale">
                    <p class="agent-step-rationale">${esc(row.rationaleText)}</p>
                    ${row.checkText ? `<small class="agent-step-check">${esc(row.checkText)}</small>` : ""}
                  </div>
                  <div class="plan-col-op"><span class="relation-label ${row.riskClass}">${esc(row.opText)}</span></div>
                </div>
                ${inlineOptsHtml}
              </li>`;
            }).join("")}
          </ol>
        </div>`
      : "";

    const adjustmentsMarkup = plan ? adjustmentList(plan) : "";
    return `<div class="plan-subsection agent-plan-block" role="region" aria-label="단계별 실행 계획 및 맞춤 옵션">
      <div class="plan-subsection-head">
        <div class="plan-subsection-title-group">
          <h3 class="plan-subsection-title">단계별 실행 계획 및 맞춤 옵션</h3>
          ${strategyHtml}
          <span id="unified-plan-status-slot">${this.planStatusBadgeHtml()}</span>
          ${skippedChip}
        </div>
        ${memoryBtn}
      </div>
      ${showDest ? `<p class="clone-destination">${icon("arrow")}확정 대상 위치 · ${esc(plan.target.subscriptionName)} / <b>${esc(plan.target.resourceGroup)}</b></p>` : ""}
      ${fallbackHtml}
      ${learnDrawerHtml}
      ${recalledHtml}
      ${ledgerHtml}
      <div id="unified-adjustments-zone" class="unified-adjustments-zone">${adjustmentsMarkup}</div>
    </div>`;
  }

  unifiedFooterZoneHtml(locked) {
    const m = this.model, plan = m.plan;
    const clone = m.mode === "clone";
    if (plan) {
      return `<div class="bundle-plan plan-confirmed-footer-wrap">
        ${clone ? "" : `<label class="check-label"><input id="bundle-approve" type="checkbox" ${m.approved ? "checked" : ""} ${locked}>복원 전 현재 상태를 안전 백업으로 먼저 보관하고, 위 계획대로 실제 리소스를 복원합니다.</label>`}
        <div class="plan-approval-footer">
          <small class="plan-expiry-note">유효 시각 ${this.time(plan.expiresAt)} · 중간 실패 시 자동 롤백하지 않으며 안전 백업이 보존됩니다.</small>
          <div class="plan-execute-row">
            <button class="button primary" type="button" data-bundle="execute" disabled>${icon(clone ? "layers" : "restore")}${clone ? "복제 실행" : "안전 백업 후 복원"}</button>
            <button class="button ghost small" type="button" data-bundle="review" ${locked}>${icon("refresh")}계획 다시 검증</button>
            <small class="field-hint" data-gate="execute" role="status"></small>
          </div>
        </div>
      </div>`;
    }
    const ids = new Set(bundleSelection(this.graph, m.selected, m.includeRelated, m.excludedRelated).map((n) => key(n.id)));
    const hasAddresses = (this.graph?.addresses || []).some((addr) => ids.has(key(addr.from)));
    const { topChosen } = this.relatedContext();
    const gatewayWithAddresses = clone && hasAddresses && topChosen.some((node) => node.resourceType === "microsoft.network/applicationgateways");
    const noteText = this.planStale
      ? "계획 분기 또는 맞춤 옵션이 변경되었습니다. 변경된 내용으로 실행 계획을 다시 확정하세요."
      : clone
        ? (gatewayWithAddresses
            ? "원본은 변경하지 않으며, 생성 후 지정한 백엔드 주소로 상태 프로브가 연결됩니다."
            : "원본 리소스는 변경하지 않습니다. 위 실행 계획과 맞춤 옵션을 확인한 뒤 계획을 확정하세요.")
        : (m.mode === "create"
            ? "부재가 확인된 리소스를 원래 위치·이름으로 재생성할 계획을 검증·확정합니다."
            : "적용 직전 현재 형상을 안전 백업으로 먼저 보관합니다. 복원 계획을 검증·확정하세요.");
    const reviewLabel = this.planStale
      ? (clone ? "변경 사항으로 복제 계획 확정" : "변경 사항으로 복원 계획 확정")
      : (clone ? "복제 계획 확정" : "복원 계획 확정");
    return `<div class="plan-approval-footer is-draft-footer">
      <small class="plan-expiry-note">${esc(noteText)}</small>
      <div class="plan-review-trigger">
        <button class="button primary" type="button" data-bundle="review" ${locked}>${icon("shield")}${esc(reviewLabel)}</button>
        <small class="field-hint" data-gate="review" role="status"></small>
      </div>
    </div>`;
  }

  failureReplanSectionHtml(locked) {
    const fail = this.model?.failedExecution;
    if (!fail || typeof fail !== "object") return "";
    const isClone = this.model?.mode === "clone";
    const appliedCount = Array.isArray(fail.alreadyAppliedResourceIds) ? fail.alreadyAppliedResourceIds.length : 0;
    const stepLabel = fail.failedStep?.name
      ? `단계 ${esc(fail.failedStep.step || 1)} (${esc(fail.failedStep.name)})`
      : "실행 단계";
    const learnLinks = Array.isArray(fail.learnReferences)
      ? fail.learnReferences.filter((r) => typeof r?.url === "string" && r.url.startsWith("https://learn.microsoft.com/"))
      : [];
    const learnRowHtml = learnLinks.length
      ? `<div class="agent-replan-learn"><span>${icon("globe")}Microsoft Learn 공식 문서:</span>${learnLinks.map((ref) => `<a class="agent-learn-link" href="${esc(ref.url)}" target="_blank" rel="noopener noreferrer">${icon("external")}${esc(ref.title || ref.url)}</a>`).join("")}</div>`
      : "";
    return `<section class="agent-replan-recovery" data-persist role="region" aria-label="실행 오류 진단 및 계획 재수립">
      <div class="agent-replan-head">
        <div class="plan-subsection-title-group">
          <h3 class="plan-subsection-title">${icon("alert")}실행 중단 · 오류 및 현재 Azure 상태 진단</h3>
          ${fail.errorCode ? `<span class="side-badge status-critical">${esc(fail.errorCode)}</span>` : ""}
          ${fail.safetyRunId ? `<span class="count-pill">안전 백업 보존됨 · ${esc(fail.safetyRunId)}</span>` : ""}
          ${appliedCount ? `<span class="side-badge verified">선행 완료 ${appliedCount}개 재사용 가능</span>` : ""}
        </div>
        <button type="button" class="button primary small" data-bundle="replan-from-failure" ${locked}>${icon("refresh")}오류 · 현재 상태 반영하여 계획 다시 수립</button>
      </div>
      <p class="agent-replan-error"><strong>${stepLabel}:</strong> ${esc(fail.errorMessage || "")}</p>
      ${fail.liveSummary ? `<p class="agent-replan-live">${icon("pulse")}<span><strong>현재 Azure 상태 확인:</strong> ${esc(fail.liveSummary)}</span></p>` : ""}
      <p class="agent-replan-guidance">${esc(fail.operatorGuidance || "")}${isClone && fail.suggestedClonePrefix ? ` (추천 접두사: <code>${esc(fail.suggestedClonePrefix)}</code>)` : ""}</p>
      ${learnRowHtml}
    </section>`;
  }

  renderEmbedded() {
    const m = this.model, graph = this.graph;
    const isClone = m.mode === "clone";
    const chosen = bundleSelection(graph, m.selected, m.includeRelated, m.excludedRelated);
    const locked = (m.busy || this.isJobRunning()) ? "disabled" : "";
    const gatewayNode = chosen.find((node) => node.resourceType === "microsoft.network/applicationgateways");
    const gatewayPresent = gatewayNode ? this.state.current?.[key(gatewayNode.id)]?.status : "";
    const stepInfo = this.unifiedStepSummaryInfo();
    const step3Expanded = this.isStep3Expanded();
    const diagActionHtml = gatewayNode && !isClone && step3Expanded
      ? `<button type="button" class="button small" data-bundle="diagnose" data-id="${esc(gatewayNode.id)}" ${m.busy || this.isJobRunning() || gatewayPresent !== "present" ? "disabled" : ""}>${icon("pulse")}백엔드 · WAF 진단</button>`
      : "";

    let innerBodyHtml = "";
    if (this.isJobRunning() || m.result) {
      innerBodyHtml = `<div class="panel-body restore-plan-body">${this.activeJobView()}${this.resultView()}</div>`;
    } else {
      const orderedSteps = this.orderedPlanNodes();
      const stepNumByNodeKey = new Map(orderedSteps.map((s) => [s.nodeKey, s.step]));
      const confirmedSteps = Array.isArray(m.plan?.agentPlan?.steps) && m.plan.agentPlan.steps.length
        ? m.plan.agentPlan.steps
        : (Array.isArray(m.plan?.actions) ? m.plan.actions : []);
      confirmedSteps.forEach((stepItem, idx) => {
        const srcKey = key(stepItem.sourceResourceId || stepItem.resourceId || "");
        if (srcKey) stepNumByNodeKey.set(srcKey, Number(stepItem.step) || (idx + 1));
      });
      const optionNotesBySource = new Map();
      const optionsByStepNum = new Map();
      if (isClone) {
        this.smartCloneFields(locked, {
          includeShareable: false,
          stepNumByNodeKey,
          optionNotesBySource,
          optionsByStepNum,
          asFlatList: true,
        });
      } else {
        this.restorePropertyFields(locked, {
          stepNumByNodeKey,
          optionNotesBySource,
          optionsByStepNum,
          asFlatList: true,
        });
      }
      const orphanOpts = optionsByStepNum.get(999) || [];
      const orphanSectionHtml = orphanOpts.length
        ? `<div class="plan-subsection plan-tailored-options">
            <div class="plan-subsection-head">
              <div class="plan-subsection-title-group">
                <h3 class="plan-subsection-title">추가 맞춤 옵션</h3>
              </div>
            </div>
            <div class="plan-option-list">${orphanOpts.join("")}</div>
          </div>`
        : "";
      innerBodyHtml = `<div class="panel-body restore-plan-body"><div class="bundle-review unified-plan-workbench">
        ${this.failureReplanSectionHtml(locked)}
        ${this.branchingSectionHtml(locked)}
        <div id="unified-plan-zone" class="unified-plan-zone">${this.unifiedPlanZoneHtml(locked, orderedSteps, optionNotesBySource, optionsByStepNum)}</div>
        ${orphanSectionHtml}
        ${this.advancedOptionsDrawer(locked, { omitExtraBundle: true })}
        <div id="unified-footer-zone" class="unified-footer-zone">${this.unifiedFooterZoneHtml(locked)}</div>
      </div></div>`;
    }

    const step3Html = restoreStepSectionHtml({
      step: 3,
      title: isClone ? "복제 계획 및 옵션" : "복원 계획 및 옵션",
      ariaLabel: isClone ? "3단계 · 복제 계획 및 옵션" : "3단계 · 복원 계획 및 옵션",
      state: stepInfo.state,
      expanded: step3Expanded,
      canToggle: true,
      summaryHtml: stepInfo.summaryHtml,
      summaryTitle: stepInfo.summaryText,
      badgeText: stepInfo.badgeText,
      badgeClass: stepInfo.badgeClass,
      headerActionsHtml: diagActionHtml,
      extraClass: "restore-plan-panel restore-unified-pane",
      bodyHtml: innerBodyHtml,
    }, { esc, icon });
    this.root.innerHTML = `<div class="restore-plan-workspace">
      ${m.error ? `<div class="notice error" role="alert">${icon("alert")}${esc(m.error)}</div>` : ""}
      <div class="restore-plan-steps-stack">
        ${step3Html}
      </div>
      ${this.diagnostics ? this.diagnosticView() : ""}
    </div>`;
  }

  activeJobView() {
    return jobProgressHtml(this.activeJob, { time: (value) => this.time(value) });
  }

  resultView() {
    return jobResultHtml(this.model.result, { tenantId: this.state?.workspace?.tenantId || "" });
  }

  wantTargets() {
    const m = this.model;
    if (m.mode !== "clone" || typeof this.api?.restoreTargets !== "function") return;
    const t = this.targets ||= { loading: false, loaded: false, error: "", enabled: false, currentSubscription: "", subscriptions: [], groups: {}, networks: {}, networkLoading: {} };
    t.networks ||= {};
    t.networkLoading ||= {};
    const sid = m.targetSubscription || t.currentSubscription || this.state?.workspace?.subscription || "";
    const needNetworks = Boolean(sid) && this.hasSharedNetworkEdges();
    if (!t.loading && !t.error && (!t.loaded || (t.enabled && sid && !t.groups[sid]))) {
      t.loading = true;
      this.api.restoreTargets(sid).then((data) => {
        if (!this.alive) return;
        Object.assign(t, { enabled: data.enabled === true, currentSubscription: data.currentSubscription || "",
          subscriptions: Array.isArray(data.subscriptions) ? data.subscriptions : [], loaded: true });
        const resolvedSid = data.subscriptionId || sid;
        if (resolvedSid) t.groups[resolvedSid] = Array.isArray(data.resourceGroups) ? data.resourceGroups : [];
      }).catch((error) => {
        t.error = error instanceof Error ? error.message : "복제 대상을 조회하지 못했습니다.";
      }).finally(() => { t.loading = false; if (this.alive) this.render(); });
      return;
    }
    if (t.loaded && t.enabled && needNetworks && !t.networks[sid] && !t.networkLoading[sid]) {
      t.networkLoading[sid] = true;
      this.api.restoreTargets(sid, { networks: true }).then((data) => {
        if (!this.alive) return;
        const resolvedSid = data.subscriptionId || sid;
        t.networks[resolvedSid] = Array.isArray(data.virtualNetworks) ? data.virtualNetworks : [];
      }).catch(() => {
        t.networks[sid] = [];
      }).finally(() => { t.networkLoading[sid] = false; if (this.alive) this.render(); });
    }
  }

  targetSubscriptionId() { return this.model.targetSubscription || this.targets?.currentSubscription || ""; }

  confirmValue() { return this.model.plan?.confirmation || this.state?.workspace?.scopeConfirmation || this.state?.workspace?.resourceGroup || ""; }

  modalControls() {
    const dlg = this.dialogElement || this.root?.ownerDocument?.getElementById?.("app-dialog") || null;
    if (!dlg) return null;
    const open = this.openDialog || ((title, body, actionsHtml = "") => {
      const h2 = dlg.querySelector("#dialog-title");
      const bodyEl = dlg.querySelector("#dialog-body");
      const actEl = dlg.querySelector("#dialog-actions");
      if (h2) h2.textContent = title;
      if (bodyEl) bodyEl.innerHTML = body;
      if (actEl) actEl.innerHTML = actionsHtml;
      if (!dlg.open) dlg.showModal?.();
    });
    const close = this.closeDialog || (() => { if (dlg.open) dlg.close?.(); });
    return { dialogElement: dlg, openDialog: open, closeDialog: close };
  }

  targetContextInfo() {
    const m = this.model, t = this.targets;
    const sid = this.targetSubscriptionId();
    const groups = t?.groups?.[sid];
    const names = new Map((t?.subscriptions || []).map((item) => [item.subscriptionId.toLowerCase(), item.name]));
    const graphNodes = this.graph?.nodes || [];
    const chosen = graphNodes.length ? bundleSelection(this.graph, m.selected || [], m.includeRelated, m.excludedRelated) : [];
    const primaryNode = chosen.find((n) => !n.parentId) || chosen[0] || null;
    const sourceRg = primaryNode ? (String(primaryNode.id || "").split("/")[4] || "") : (this.state?.workspace?.resourceGroup || "");
    const sourceLocations = [...new Set(chosen.map((node) => node.location).filter((loc) => loc && loc.toLowerCase() !== "global"))];
    const groupLocations = (groups || []).map((group) => group.location).filter(Boolean);
    const locationChoices = [...new Set([...sourceLocations, ...groupLocations, ...COMMON_LOCATIONS].map((loc) => loc.toLowerCase()))];
    const defaultLocLabel = sourceLocations.length ? `원본 리전 (${sourceLocations.join(", ")})` : "원본 리전 유지";
    const subLabel = names.get(sid.toLowerCase()) || sid || "현재 구독";
    const targetRgMeta = (groups || []).find((g) => key(g.name) === key(m.targetGroup || ""));
    const effectiveRegion = m.targetLocation || targetRgMeta?.location || sourceLocations[0] || "";
    return { sid, groups, names, chosen, sourceRg, sourceLocations, locationChoices, defaultLocLabel, subLabel, effectiveRegion };
  }

  cloneNamingFieldHtml(locked) {
    const m = this.model;
    const nameMode = CLONE_NAME_MODES.includes(m.cloneNameMode) ? m.cloneNameMode : "prefix";
    const { topChosen } = this.relatedContext();
    const directIds = new Set((m.selected || []).map(key));
    const primaryNodes = topChosen.filter((node) => directIds.has(key(node.id)));
    const companionNodes = topChosen.filter((node) => !directIds.has(key(node.id)));
    const orderedNodes = [...primaryNodes, ...companionNodes];
    const modeButtons = [
      ["prefix", "접두사"],
      ["suffix", "접미사"],
      ["sequence", "일련 번호"],
      ["direct", "직접 지정"],
    ].map(([id, label]) => `<button type="button" class="segmented-choice ${nameMode === id ? "active" : ""}" data-clone-name-mode="${id}" aria-pressed="${nameMode === id}" ${locked}>${label}</button>`).join("");

    let bodyHtml = "";
    if (nameMode === "prefix") {
      bodyHtml = `<div class="smart-clone-grid"><label class="field"><span class="field-label">이름 접두사${m.targetGroup ? " (선택)" : ""}</span><input type="text" id="bundle-prefix" maxlength="20" value="${esc(m.clonePrefix || "")}" placeholder="${m.targetGroup ? "비워 두면 원본 이름 유지" : "예: copy, dr, stg"}" ${locked}></label></div>`;
    } else if (nameMode === "suffix") {
      bodyHtml = `<div class="smart-clone-grid"><label class="field"><span class="field-label">이름 접미사${m.targetGroup ? " (선택)" : ""}</span><input type="text" id="bundle-suffix" maxlength="30" value="${esc(m.cloneSuffix || "")}" placeholder="${m.targetGroup ? "비워 두면 원본 이름 유지" : "예: copy, dr, blue, v2"}" ${locked}></label></div>`;
    } else if (nameMode === "sequence") {
      bodyHtml = `<div class="smart-clone-grid"><div class="field"><div class="field-label"><label for="bundle-sequence">일련 번호</label>${helpTipHtml("일련 번호", "원본 이름 끝의 번호(예: -01)를 바꾸거나, 번호가 없으면 뒤에 붙입니다.")}</div><div class="sequence-input-row"><button type="button" class="button small seq-step-btn" data-seq-step="-1" aria-label="일련 번호 1 감소" ${locked}>−</button><input type="text" id="bundle-sequence" inputmode="numeric" maxlength="8" value="${esc(m.cloneSequence || "")}" placeholder="예: 02, 001" ${locked}><button type="button" class="button small seq-step-btn" data-seq-step="1" aria-label="일련 번호 1 증가" ${locked}>+</button></div></div></div>`;
    } else if (nameMode === "direct") {
      const directMap = m.directNames || {};
      const fields = orderedNodes.map((node) => {
        const isPrimary = directIds.has(key(node.id));
        const labelText = isPrimary
          ? (primaryNodes.length <= 1 ? `새 리소스 이름 (${node.name})` : `새 이름 · ${node.name}`)
          : `동반 리소스 새 이름 · ${node.name} (${node.label || "연관"})`;
        const val = directMap[key(node.id)] ?? "";
        return `<label class="field"><span class="field-label">${esc(labelText)}</span><input type="text" data-direct-name="${esc(node.id)}" maxlength="80" value="${esc(val)}" placeholder="${esc(m.targetGroup ? node.name : `${node.name}-copy`)}" ${locked}></label>`;
      }).join("");
      bodyHtml = `<div class="smart-clone-grid">${fields}</div>`;
    }

    return `<div class="clone-naming-block field-span-2">
      <div class="field">
        <span class="field-label">새 리소스 이름 지정 방식</span>
        <div class="segmented-choices" role="group" aria-label="새 리소스 이름 지정 방식">${modeButtons}</div>
      </div>
      ${bodyHtml}
    </div>`;
  }

  prefixFieldHtml(locked) {
    return this.cloneNamingFieldHtml(locked);
  }

  targetFields(locked, { includePrefix = true } = {}) {
    const m = this.model, t = this.targets;
    const prefixMarkup = includePrefix ? this.cloneNamingFieldHtml(locked) : "";
    if (!t || (t.loading && !t.loaded)) return `<div class="operation-strip" role="status"><span class="spinner"></span>복제할 수 있는 구독·리소스 그룹을 조회하고 있습니다.</div>${prefixMarkup}`;
    if (t.error) return `<div class="notice error" role="alert">${esc(t.error)}</div><button class="button small" data-bundle="retarget" ${locked}>${icon("refresh")}대상 다시 조회</button>${prefixMarkup}`;
    if (!t.enabled) return `${prefixMarkup}${helpTipHtml("복제 대상", "구성된 범위 안에서 새 리소스 이름을 지정해 복제합니다.")}`;
    const { subLabel, sourceRg, effectiveRegion } = this.targetContextInfo();
    const crossSub = Boolean(m.targetSubscription && m.targetSubscription.toLowerCase() !== t.currentSubscription.toLowerCase());
    const segments = m.targetGroup
      ? [
          { kind: "구독", value: subLabel, icon: "cloud", sub: crossSub ? "타 구독" : "현재" },
          { kind: "리소스 그룹", value: m.targetGroup, icon: "folder" },
        ]
      : [
          { kind: "구독", value: subLabel, icon: "cloud", sub: "현재" },
          sourceRg
            ? { kind: "리소스 그룹", value: sourceRg, icon: "folder", sub: "원본 유지" }
            : { kind: "리소스 그룹", value: "원본과 같은 리소스 그룹 유지", icon: "folder" },
        ];
    const regionPill = effectiveRegion
      ? `<span class="count-pill" title="배포 리전">${esc(m.targetLocation ? `리전 지정 · ${m.targetLocation}` : effectiveRegion)}</span>`
      : "";
    const pickerBar = pickerTriggerHtml({
      ariaLabel: "대상 구독 · 리소스 그룹 · 리전",
      segments,
      metaHtml: regionPill,
      buttonLabel: "대상 위치 선택",
      actionAttr: 'data-bundle="pick-target"',
      disabled: Boolean(locked),
    }, { esc, icon });
    return `<div class="clone-target">
      <div class="field"><span class="field-label">대상 구독 · 리소스 그룹 · 리전</span>${pickerBar}</div>
      ${crossSub ? `<small class="field-hint">타 구독(${esc(subLabel)}) 복제 시 구독 경계를 넘는 공유 참조는 쓸 수 없어 연관 리소스를 함께 복제하고 대상 구독 서브넷을 연결합니다.</small>` : ""}
      ${prefixMarkup}
    </div>`;
  }

  relatedContext() {
    const graph = this.graph;
    if (!graph || !Array.isArray(graph.nodes)) return { chosen: [], topChosen: [], relatedEdges: [], nodes: new Map() };
    const m = this.model;
    const nodes = new Map(graph.nodes.map((node) => [key(node.id), node]));
    const directIds = new Set((m.selected || []).map(key));
    const baseChosen = bundleSelection(graph, m.selected || [], true, []);
    const baseIds = new Set(baseChosen.map((node) => key(node.id)));
    const relatedEdges = [...new Map((graph.edges || [])
      .filter((edge) => edge.kind === "reference" && baseIds.has(key(edge.from)) && nodes.has(key(edge.to)) && !directIds.has(key(edge.to)))
      .map((edge) => [key(edge.to), edge])).values()];
    const chosen = bundleSelection(graph, m.selected || [], m.includeRelated, m.excludedRelated);
    const topChosen = chosen.filter((node) => !node.parentId);
    return { chosen, topChosen, relatedEdges, nodes };
  }

  restoreConfigControlsHtml(locked) {
    const { chosen, topChosen, relatedEdges, nodes } = this.relatedContext();
    const m = this.model;
    const alerts = [];
    for (const node of topChosen) {
      const obs = this.state?.current?.[key(node.id)];
      if (m.mode === "update" && obs?.status === "present") {
        if (node.resourceType === "microsoft.network/applicationgateways" && obs.operationalState === "Stopped") {
          alerts.push(`${node.name}: 현재 중지(Stopped) 상태입니다. 복원(PUT) 적용 시 Azure 동작에 따라 자동으로 시작(Running)됩니다.`);
        }
        if (["Failed", "Canceled"].includes(obs.provisioningState)) {
          alerts.push(`${node.name}: 현재 프로비저닝 ${obs.provisioningState} 상태입니다. 정상 백업 형상을 재적용해 복구합니다.`);
        }
      }
    }
    const leftOut = new Set((m.excludedRelated || []).map(key));
    const presentCompanionEdges = relatedEdges.filter(
      (edge) => this.state?.current?.[key(edge.to)]?.status !== "missing",
    );
    const companionField = this.embedded && presentCompanionEdges.length
      ? `<div class="field field-span-2"><span class="field-label">연결된 리소스 함께 되돌리기 (선택)</span><div class="companion-inline">${presentCompanionEdges.map((edge) => {
          const rNode = nodes.get(key(edge.to));
          const checked = m.includeRelated && !leftOut.has(key(edge.to));
          return `<label class="check-label companion-option ${checked ? "checked" : ""}"><input type="checkbox" data-restore-companion="${esc(edge.to)}" ${checked ? "checked" : ""} ${locked}><span class="companion-option-text"><strong>${esc(rNode?.name || edge.to)}</strong><small>(${esc(rNode?.label || "연관")})</small></span></label>`;
        }).join("")}</div></div>`
      : "";
    const immutableField = chosen.length && m.mode === "update"
      ? `<div class="field field-span-2"><span class="field-label">불변·충돌 속성 처리</span><div class="segmented-choices" role="group" aria-label="불변 및 충돌 속성 처리 방식"><button type="button" class="segmented-choice ${m.immutableConflict !== "block" ? "active" : ""}" data-immutable-choice="keep-current" aria-pressed="${m.immutableConflict !== "block"}" ${locked}>가능한 속성 복원 · 불변 항목 현재 값 유지 (권장)</button><button type="button" class="segmented-choice ${m.immutableConflict === "block" ? "active" : ""}" data-immutable-choice="block" aria-pressed="${m.immutableConflict === "block"}" ${locked}>불변·충돌 차이 시 중단</button></div></div>`
      : "";
    const alertsHtml = alerts.map((text) => `<p class="decision-alert" role="note">${icon("alert")}<span>${esc(text)}</span></p>`).join("");
    const gridHtml = companionField || immutableField
      ? `<div class="smart-clone-grid">${companionField}${immutableField}</div>`
      : "";
    return `${alertsHtml}${gridHtml}`;
  }

  smartCloneFields(locked, {
    prependHtml = "",
    includeShareable = true,
    stepNumByNodeKey = null,
    optionNotesBySource = null,
    optionsByStepNum = null,
    asFlatList = false,
  } = {}) {
    const { chosen, topChosen, relatedEdges, nodes } = this.relatedContext();
    if (!chosen.length) {
      return prependHtml ? `<div class="${asFlatList ? "plan-option-list" : "smart-clone-grid"}">${prependHtml}</div>` : "";
    }
    const graph = this.graph;
    const m = this.model;
    const selectedIds = new Set(chosen.map((node) => key(node.id)));
    const leftOut = new Set((m.excludedRelated || []).map(key));
    const smartDns = m.smartDnsLabels || {};
    const smartIps = m.smartPrivateIps || {};
    const bindings = m.referenceBindings || {};

    const { subnetLookup, vnetLookup } = this.networkLookup();
    const stepMeta = (node) => {
      if (!node || !(stepNumByNodeKey instanceof Map)) {
        return { stepOrder: 999, stepAnchor: "", sourceNodeKey: "", targetDisplay: "" };
      }
      const nKey = key(node.id);
      const stepNum = stepNumByNodeKey.get(nKey);
      if (!stepNum) return { stepOrder: 999, stepAnchor: "", sourceNodeKey: nKey, targetDisplay: "" };
      const targetName = resolveCloneTargetName(node, m) || node.name;
      return {
        stepOrder: stepNum,
        stepAnchor: String(stepNum),
        sourceNodeKey: nKey,
        targetDisplay: targetName,
      };
    };
    const recordNote = (nodeKey, label) => {
      if (!(optionNotesBySource instanceof Map) || !nodeKey) return;
      const prev = optionNotesBySource.get(nodeKey);
      optionNotesBySource.set(nodeKey, prev ? `${prev}, ${label}` : `맞춤 옵션: ${label}`);
    };

    const entries = [];
    if (prependHtml) entries.push({ stepOrder: 0, html: prependHtml });

    const sharedNetEdges = [];
    const seenRefs = new Set();
    for (const edge of graph.edges || []) {
      if (!selectedIds.has(key(edge.from)) || selectedIds.has(key(edge.to)) || edge.kind !== "shared") continue;
      const refId = edge.referenceId || edge.to;
      const refLow = key(refId);
      if (!refLow.includes("/microsoft.network/virtualnetworks/") || seenRefs.has(refLow)) continue;
      const fromNode = chosen.find((n) => key(n.id) === key(edge.from));
      if (this.isCrossBoundary() && fromNode?.resourceType?.startsWith("microsoft.network/loadbalancers") && !refLow.includes("/subnets/")) {
        continue;
      }
      seenRefs.add(refLow);
      sharedNetEdges.push({ refId, refLow, isSubnet: refLow.includes("/subnets/"), fromNode, fromName: fromNode?.name || "" });
    }

    sharedNetEdges.forEach(({ refId, refLow, isSubnet, fromNode, fromName }, idx) => {
      const boundVal = bindings[refLow] || "";
      const mustRebind = this.isCrossBoundary();
      const subHit = isSubnet && boundVal ? subnetLookup.get(key(boundVal)) : null;
      const vnetHit = !isSubnet && boundVal ? vnetLookup.get(key(boundVal)) : null;
      let segments = [];
      let metaHtml = "";
      if (boundVal) {
        if (subHit) {
          segments = [
            { kind: "RG", value: subHit.vnet.resourceGroup, icon: "folder" },
            { kind: "VNet", value: subHit.vnet.name, icon: "network" },
            { kind: "서브넷", value: subHit.sub.name },
          ];
          if (subHit.sub.addressPrefixes?.length) {
            metaHtml = `<code class="cidr-pill">${esc(subHit.sub.addressPrefixes.join(", "))}</code>`;
          }
        } else if (vnetHit) {
          segments = [
            { kind: "RG", value: vnetHit.resourceGroup, icon: "folder" },
            { kind: "VNet", value: vnetHit.name, icon: "network", sub: vnetHit.location || "" },
          ];
        } else {
          segments = [{ kind: isSubnet ? "서브넷" : "VNet", value: shortNetworkPath(boundVal), icon: "network", title: boundVal }];
        }
      } else if (!mustRebind) {
        segments = [{ kind: isSubnet ? "공유 서브넷" : "공유 VNet", value: shortNetworkPath(refId), sub: "원본 그대로 공유", icon: "network", title: refId }];
      }
      const bar = pickerTriggerHtml({
        ariaLabel: `${isSubnet ? "연결할 서브넷" : "연결할 가상 네트워크"} (${fromName})`,
        segments,
        emptyTitle: isSubnet ? "대상 환경의 서브넷을 선택하세요" : "대상 환경의 가상 네트워크를 선택하세요",
        emptyHint: "타 구독·리전 복제 시 필수",
        metaHtml,
        buttonLabel: boundVal || !mustRebind ? "네트워크 변경" : (isSubnet ? "서브넷 선택" : "네트워크 선택"),
        actionAttr: `data-bundle-pick-binding="${esc(refId)}" data-binding-mode="${isSubnet ? "subnet" : "vnet"}" data-binding-idx="${idx}"`,
        disabled: Boolean(locked),
        attention: Boolean(mustRebind && !boundVal),
      }, { esc, icon });
      const meta = stepMeta(fromNode);
      recordNote(meta.sourceNodeKey, isSubnet ? "서브넷 연결" : "VNet 연결");
      const anchorHtml = meta.stepAnchor
        ? `<span class="option-step-anchor">단계 ${esc(meta.stepAnchor)} · <b data-option-name-for="${esc(meta.sourceNodeKey)}">${esc(meta.targetDisplay)}</b></span> `
        : "";
      entries.push({
        stepOrder: meta.stepOrder,
        html: `<div class="field config-item-card is-active field-span-2"><span class="field-label">${anchorHtml}${isSubnet ? "연결할 서브넷" : "연결할 가상 네트워크"} (${esc(fromName)})${mustRebind ? " — 필수" : ""}</span>${bar}</div>`,
      });
    });

    const deferredMap = m.deferredPortal || {};
    if (includeShareable && !this.isCrossBoundary()) {
      const shareableEdges = relatedEdges.filter((edge) => edge.relation !== "required" && edge.relationClass !== "exclusive");
      for (const edge of shareableEdges) {
        const rNode = nodes.get(key(edge.to));
        const sharedMode = !m.includeRelated || leftOut.has(key(edge.to));
        const itemKey = `companion:${key(edge.to)}`;
        entries.push({
          stepOrder: 1,
          html: configItemCardHtml({
            itemKey,
            title: `${rNode?.label || "연관 정책"} 함께 복제·생성`,
            subtitle: rNode?.name || edge.to,
            checked: !sharedMode,
            deferredHint: "새 정책 리소스를 만들지 않고 원본 정책 공유를 유지합니다 · 완료 후 포털에서 별도 정책 생성·연결 가능",
            bodyHtml: `<div class="segmented-choices" role="group" aria-label="${esc(rNode?.name || edge.to)} 처리 방식"><button type="button" class="segmented-choice ${!sharedMode ? "active" : ""}" data-shareable-choice="clone" data-shareable-id="${esc(edge.to)}" aria-pressed="${!sharedMode}" ${locked}>새 리소스로 함께 복제</button><button type="button" class="segmented-choice ${sharedMode ? "active" : ""}" data-shareable-choice="share" data-shareable-id="${esc(edge.to)}" aria-pressed="${sharedMode}" ${locked}>원본 그대로 공유</button></div>`,
            locked,
          }),
        });
      }
    }

    const smartPoolIps = m.smartPoolIps || {};
    for (const node of topChosen) {
      for (const pool of node.cloneHints?.backendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const itemKey = `lbpool:${pKey}`;
        const checked = !deferredMap[itemKey] && m.backendPoolMode !== "empty";
        const poolMode = m.backendPoolMode === "empty" ? "placeholder" : (m.backendPoolMode || "placeholder");
        const vnetMeta = vnetLookup.get(key(bindings[key(pool.vnetId || "")] || pool.vnetId || ""));
        const cidrs = (vnetMeta?.subnets || []).flatMap((s) => s.addressPrefixes || []);
        const autoIp = m.smartPoolIps?.[pKey] || suggestSampleIp(cidrs, pool.sampleIps || [], pool.sampleIps || []) || pool.suggestedPlaceholderIp || "";
        const autoLabel = autoIp && !this.isCrossBoundary() ? ` · ${autoIp}` : "";
        const ipInputHtml = poolMode === "placeholder"
          ? `<label class="field"><span class="field-label">백엔드 사설 IP 지정 (쉼표로 복수 입력 가능)</span><input type="text" data-smart-pool-ip="${esc(pKey)}" value="${esc(smartPoolIps[pKey] ?? "")}" placeholder="${esc(autoIp || "예: 10.224.0.250, 10.224.0.251")}" ${locked}></label>`
          : `<small class="field-hint">원본 백엔드 사설 IP(${esc((pool.sampleIps || []).join(", ") || `${pool.ipCount}개`)})를 그대로 유지합니다.</small>`;
        const childPoolNode = chosen.find((c) => c.parentId && key(c.parentId) === key(node.id) && key(c.name) === key(pool.name));
        const meta = childPoolNode && stepNumByNodeKey?.has(key(childPoolNode.id))
          ? { stepOrder: stepNumByNodeKey.get(key(childPoolNode.id)), stepAnchor: String(stepNumByNodeKey.get(key(childPoolNode.id))), sourceNodeKey: key(node.id), targetDisplay: `${resolveCloneTargetName(node, m) || node.name} / ${pool.name}` }
          : stepMeta(node);
        recordNote(childPoolNode ? key(childPoolNode.id) : meta.sourceNodeKey, `백엔드 풀(${pool.name})`);
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: `Load Balancer 백엔드 풀 (${pool.name})`,
            subtitle: node.name,
            checked,
            deferredHint: "빈 백엔드 풀로 먼저 생성하여 원본 NIC·서버 간섭을 방지합니다 · 완료 후 포털(백엔드 풀)에서 대상 직접 연결",
            bodyHtml: `<div class="segmented-choices" role="group" aria-label="백엔드 풀 구성 방식"><button type="button" class="segmented-choice ${poolMode === "placeholder" ? "active" : ""}" data-pool-choice="placeholder" aria-pressed="${poolMode === "placeholder"}" ${locked}>사설 IP 지정 생성 (권장${esc(autoLabel)})</button><button type="button" class="segmented-choice ${poolMode === "keep" ? "active" : ""}" data-pool-choice="keep" aria-pressed="${poolMode === "keep"}" ${locked}>원본 IP 유지</button></div>${ipInputHtml}`,
            locked,
            span2: true,
          }),
        });
      }
    }

    const smartAgwPools = m.smartAgwPools || {};
    for (const node of topChosen) {
      for (const pool of node.cloneHints?.agwBackendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const itemKey = `agwpool:${pKey}`;
        const checked = !deferredMap[itemKey];
        const currentVal = smartAgwPools[pKey] ?? (pool.targets || []).join(", ");
        const meta = stepMeta(node);
        recordNote(meta.sourceNodeKey, `백엔드 풀(${pool.name})`);
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: `Application Gateway 백엔드 풀 (${pool.name})`,
            subtitle: node.name,
            checked,
            deferredHint: "빈 백엔드 풀로 먼저 생성하여 원본 운영 서버 호출을 방지합니다 · 완료 후 포털(백엔드 풀)에서 대상 IP·FQDN 입력",
            bodyHtml: `<label class="field"><span class="field-label">대상 백엔드 서버 IP · FQDN (쉼표 구분)</span><input type="text" data-smart-agw-pool="${esc(pKey)}" value="${esc(currentVal)}" placeholder="예: 10.2.0.10, app-dr.contoso.com" ${locked}></label><small class="field-hint">원본 대상: ${esc((pool.targets || []).join(", ") || "없음")}</small>`,
            locked,
            span2: true,
          }),
        });
      }
    }

    for (const node of topChosen.filter((n) => n.cloneHints?.dnsLabel)) {
      const baseDns = node.cloneHints.dnsLabel;
      const itemKey = `dns:${key(node.id)}`;
      const checked = !deferredMap[itemKey];
      const currentVal = smartDns[key(node.id)] ?? "";
      const autoHint = suggestCloneDnsLabel(baseDns, m, resolveCloneTargetName(node, m), node.name);
      const meta = stepMeta(node);
      recordNote(meta.sourceNodeKey, "공용 IP DNS 레이블");
      entries.push({
        stepOrder: meta.stepOrder,
        html: configItemCardHtml({
          itemKey,
          ...meta,
          title: "공용 IP DNS 도메인 레이블",
          subtitle: node.name,
          checked,
          deferredHint: "DNS 이름 레이블 없이 공용 IP를 먼저 생성해 중복 충돌을 방지합니다 · 완료 후 포털(구성)에서 직접 입력",
          bodyHtml: `<label class="field"><span class="field-label">새 DNS 도메인 레이블</span><input type="text" data-smart-dns="${esc(node.id)}" maxlength="63" value="${esc(currentVal)}" placeholder="${esc(autoHint || baseDns)}" ${locked}></label><small class="field-hint">리전 전체에서 유일해야 합니다 (원본: ${esc(baseDns)}).</small>`,
          locked,
        }),
      });
    }

    for (const node of topChosen) {
      for (const fe of node.cloneHints?.staticFrontends || []) {
        const ipKey = `${key(node.id)}::${key(fe.name)}`;
        const itemKey = `ip:${ipKey}`;
        const checked = !deferredMap[itemKey];
        const currentIp = smartIps[ipKey] ?? "";
        const subLow = key(fe.subnetId || "");
        const boundSub = String(bindings[subLow] || "").trim();
        const sameSubnet = Boolean(subLow) && (!boundSub || key(boundSub) === subLow);
        const targetSubMeta = subnetLookup.get(key(boundSub || fe.subnetId || ""));
        const cidrs = targetSubMeta?.sub?.addressPrefixes || [];
        const outOfCidr = Boolean(boundSub && cidrs.length && !ipInCidrs(fe.privateIPAddress, cidrs));
        if (!fe.requiresStatic && !sameSubnet && !outOfCidr && !currentIp && checked) continue;
        const cidrHint = cidrs.length ? cidrs.join(", ") : "대상 서브넷";
        const sampleIp = suggestSampleIp(cidrs, [fe.privateIPAddress], sameSubnet ? [fe.privateIPAddress] : []) || fe.suggestedPrivateIp || "";
        const restoreSample = !currentIp && sampleIp
          ? `<div class="sample-bar"><button type="button" class="sample-chip" data-sample-field="smartPrivateIps" data-sample-key="${esc(ipKey)}" data-sample-value="${esc(sampleIp)}" ${locked}>추천 IP 입력: ${esc(sampleIp)}</button></div>`
          : "";
        const deferredHint = fe.requiresStatic
          ? "대상 서브넷 대역의 충돌 없는 임시 정적 IP로 먼저 생성합니다 · 완료 후 포털(프런트엔드 IP 구성)에서 변경"
          : "동적(Dynamic) 사설 IP 자동 배정으로 먼저 생성합니다 · 완료 후 포털(프런트엔드 IP 구성)에서 정적 IP 지정 가능";
        const meta = stepMeta(node);
        recordNote(meta.sourceNodeKey, `정적 사설 IP(${fe.name})`);
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: `사설 프런트엔드 정적 IP (${fe.name})`,
            subtitle: node.name,
            checked,
            deferredHint,
            bodyHtml: `<label class="field"><span class="field-label">지정할 정적 사설 IP</span><input type="text" data-smart-ip="${esc(ipKey)}" value="${esc(currentIp)}" placeholder="${esc(sampleIp || "예: 10.0.1.250")}" ${locked}></label>${restoreSample}<small class="field-hint">${esc(cidrHint)} 대역 · 원본 ${esc(fe.privateIPAddress)}${sameSubnet ? " 제외" : ""}</small>`,
            locked,
          }),
        });
      }
    }

    for (const node of topChosen) {
      const gun = node.cloneHints?.globalUniqueNaming;
      if (gun && (m.cloneNameMode || "prefix") !== "direct") {
        const meta = stepMeta(node);
        const customName = m.smartNames?.[key(node.id)] ?? "";
        const effName = resolveCloneTargetName(node, m) || node.name;
        recordNote(meta.sourceNodeKey, "전역 고유 이름");
        const anchorHtml = meta.stepAnchor
          ? `<span class="option-step-anchor">단계 ${esc(meta.stepAnchor)} · <b data-option-name-for="${esc(meta.sourceNodeKey)}">${esc(meta.targetDisplay)}</b></span> `
          : "";
        entries.push({
          stepOrder: meta.stepOrder,
          html: `<div class="field config-item-card is-active field-span-2">
            <label class="field">
              <span class="field-label">${anchorHtml}전역 고유 리소스 이름 확인 · 개별 지정 (선택)</span>
              <input type="text" data-smart-name="${esc(node.id)}" maxlength="63" value="${esc(customName)}" placeholder="${esc(`자동 정규화: ${effName}`)}" ${locked}>
            </label>
            <small class="field-hint">생성 엔드포인트: <code data-fqdn-preview-for="${esc(key(node.id))}" data-fqdn-suffix="${esc(gun.domainSuffix || "")}">${esc(`${effName}${gun.domainSuffix || ""}`)}</code> · ${esc(gun.rule || "")}</small>
          </div>`,
        });
      }
      if (node.cloneHints?.aksNodeResourceGroup) {
        const origNrg = node.cloneHints.aksNodeResourceGroup;
        const itemKey = `aks-nrg:${key(node.id)}`;
        const checked = !deferredMap[itemKey];
        const currentNrg = m.smartAksNodeRgs?.[key(node.id)] ?? "";
        const effTarget = resolveCloneTargetName(node, m) || `${node.name}-copy`;
        const effRg = m.targetGroup || String(node.id || "").split("/")[4] || "rg";
        const effLoc = m.targetLocation || node.location || "koreacentral";
        const suggestedNrg = `MC_${effRg}_${effTarget}_${effLoc}`.slice(0, 80);
        const meta = stepMeta(node);
        recordNote(meta.sourceNodeKey, "AKS 노드 리소스 그룹");
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: "AKS 노드 리소스 그룹 이름 (nodeResourceGroup)",
            subtitle: node.name,
            checked,
            deferredHint: `원본 노드 RG(${origNrg}) 충돌을 피하도록 Azure가 새 노드 리소스 그룹을 자동 생성합니다 (권장)`,
            bodyHtml: `<label class="field"><span class="field-label">지정할 노드 리소스 그룹 이름</span><input type="text" data-smart-aks-nrg="${esc(node.id)}" maxlength="80" value="${esc(currentNrg)}" placeholder="${esc(suggestedNrg)}" ${locked}></label><small class="field-hint">대상 구독 내에 아직 존재하지 않는 새 리소스 그룹 이름이어야 합니다 (원본: ${esc(origNrg)}).</small>`,
            locked,
          }),
        });
      }
    }

    if (this.isCrossBoundary()) {
      const seenEnvRefs = new Set();
      for (const edge of graph.edges || []) {
        if (!selectedIds.has(key(edge.from)) || selectedIds.has(key(edge.to)) || edge.kind !== "shared") continue;
        const refId = edge.referenceId || edge.to;
        const refLow = key(refId);
        if (!refLow.includes("/microsoft.app/managedenvironments/") || seenEnvRefs.has(refLow)) continue;
        seenEnvRefs.add(refLow);
        const fromNode = chosen.find((n) => key(n.id) === key(edge.from));
        const meta = stepMeta(fromNode);
        const curEnv = bindings[refLow] || "";
        recordNote(meta.sourceNodeKey, "Container Apps 환경 연결");
        const anchorHtml = meta.stepAnchor
          ? `<span class="option-step-anchor">단계 ${esc(meta.stepAnchor)} · <b data-option-name-for="${esc(meta.sourceNodeKey)}">${esc(meta.targetDisplay)}</b></span> `
          : "";
        entries.push({
          stepOrder: meta.stepOrder,
          html: `<div class="field config-item-card is-active field-span-2">
            <label class="field">
              <span class="field-label">${anchorHtml}대상 Container Apps 관리형 환경 ARM ID — 필수</span>
              <input type="text" data-smart-binding-custom="${esc(refId)}" value="${esc(curEnv)}" placeholder="/subscriptions/.../providers/Microsoft.App/managedEnvironments/<env>" ${locked}>
            </label>
            <small class="field-hint">타 구독·리전 복제 시 대상 리전의 Container Apps Environment ARM ID를 연결해야 합니다.</small>
          </div>`,
        });
      }
    }

    for (const pfxEntry of this.pfxCertificateEntries(topChosen, locked, { stepNumByNodeKey, optionNotesBySource })) {
      entries.push(pfxEntry);
    }
    for (const dynEntry of this.dynamicOptionEntries(chosen, locked, { stepNumByNodeKey, optionNotesBySource })) {
      entries.push(dynEntry);
    }

    if (!entries.length) return "";
    if (stepNumByNodeKey instanceof Map) {
      entries.sort((a, b) => a.stepOrder - b.stepOrder);
    }
    if (optionsByStepNum instanceof Map) {
      const fallbackStep = stepNumByNodeKey instanceof Map && stepNumByNodeKey.size
        ? Math.min(...stepNumByNodeKey.values())
        : 1;
      for (const entry of entries) {
        const bucketKey = entry.stepOrder && entry.stepOrder !== 999 ? entry.stepOrder : fallbackStep;
        const bucket = optionsByStepNum.get(bucketKey) || [];
        bucket.push(entry.html);
        optionsByStepNum.set(bucketKey, bucket);
      }
    }
    const inner = entries.map((e) => e.html).join("");
    return asFlatList ? `<div class="plan-option-list">${inner}</div>` : `<div class="smart-clone-grid">${inner}</div>`;
  }

  pfxCertificateEntries(topChosen, locked, { stepNumByNodeKey = null, optionNotesBySource = null } = {}) {
    const m = this.model;
    const deferredMap = m.deferredPortal || {};
    const smartKv = m.smartKeyVaultCerts || {};
    const isUpdate = m.mode === "update";
    const isClone = m.mode === "clone";
    return topChosen.flatMap((node) => (node.cloneHints?.pfxCertificates || []).map((certName) => {
      const kvKey = `${key(node.id)}::${key(certName)}`;
      const itemKey = `cert:${kvKey}`;
      const checked = !deferredMap[itemKey];
      const currentKv = smartKv[kvKey] ?? "";
      const deferredHint = isUpdate
        ? "현재 게이트웨이에 등록된 인증서를 유지하고 나머지 설정을 복원합니다 · 완료 후 포털(SSL 인증서)에서 교체 가능"
        : "PFX 비밀값이 백업에 없어 호환 리스너(또는 임시 HTTP)로 먼저 생성합니다 · 완료 후 포털(SSL 인증서·수신기)에서 등록";
      const nKey = key(node.id);
      const stepNum = stepNumByNodeKey instanceof Map ? stepNumByNodeKey.get(nKey) : 0;
      if (optionNotesBySource instanceof Map) {
        const prev = optionNotesBySource.get(nKey);
        optionNotesBySource.set(nKey, prev ? `${prev}, SSL 인증서(${certName})` : `맞춤 옵션: SSL 인증서(${certName})`);
      }
      return {
        stepOrder: stepNum || 999,
        html: configItemCardHtml({
          itemKey,
          stepAnchor: stepNum ? String(stepNum) : "",
          sourceNodeKey: stepNum ? nKey : "",
          targetDisplay: stepNum ? (isClone ? (resolveCloneTargetName(node, m) || node.name) : node.name) : "",
          title: `SSL 인증서 연결 (${certName})`,
          subtitle: node.name,
          checked,
          deferredHint,
          bodyHtml: `<label class="field"><span class="field-label">Key Vault 인증서 Secret URI</span><input type="text" data-smart-kv="${esc(kvKey)}" value="${esc(currentKv)}" placeholder="https://<keyvault>.vault.azure.net/secrets/<cert>" ${locked}></label><small class="field-hint">업로드형 PFX 개인키는 백업에 포함되지 않습니다. 게이트웨이 관리 ID에 Key Vault 조회 권한이 있는 Secret URI를 입력하세요.</small>`,
          locked,
        }),
      };
    }));
  }

  pfxCertificateFields(topChosen, locked) {
    return this.pfxCertificateEntries(topChosen, locked).map((e) => e.html).join("");
  }

  dynamicOptionEntries(chosen, locked, { stepNumByNodeKey = null, optionNotesBySource = null } = {}) {
    const m = this.model;
    const isClone = m.mode === "clone";
    const deferredMap = m.deferredPortal || {};
    const smartDynamic = m.smartDynamicOptions || {};
    const dynamicList = Array.isArray(m.agentDynamicOptions) && m.agentDynamicOptions.length
      ? m.agentDynamicOptions
      : (Array.isArray(this.agentAnalysis?.discoveredOptions)
          ? this.agentAnalysis.discoveredOptions
          : (Array.isArray(m.plan?.agentPlan?.discoveredOptions) ? m.plan.agentPlan.discoveredOptions : []));
    if (!dynamicList.length) return [];

    const staticCoveredPaths = new Set([
      "name",
      "properties.dnssettings.domainnamelabel",
      "properties.noderesourcegroup",
    ]);
    const entries = [];
    for (const opt of dynamicList) {
      if (!opt?.id || !opt?.resourceId || !opt?.path) continue;
      const pLow = String(opt.path).toLowerCase();
      if (staticCoveredPaths.has(pLow)) continue;
      if (pLow.includes("frontendipconfigurations") && pLow.endsWith(".privateipaddress")) continue;
      if (pLow.includes("backendaddresspools")) continue;
      if (pLow.includes("sslcertificates") && pLow.endsWith(".keyvaultsecretid")) continue;
      const node = chosen.find((n) => key(n.id) === key(opt.resourceId));
      if (!node) continue;
      const nKey = key(node.id);
      const itemKey = `dynopt:${opt.id}`;
      const defModeLow = String(opt.defaultMode || "").toLowerCase();
      const defaultDeferred = defModeLow.includes("portal") || defModeLow.includes("defer");
      const checked = Object.hasOwn(deferredMap, itemKey)
        ? !deferredMap[itemKey]
        : !defaultDeferred;
      const curVal = Object.hasOwn(smartDynamic, opt.id)
        ? smartDynamic[opt.id]
        : (opt.suggestedValue ?? "");
      const stepNum = Number(opt.step) || (stepNumByNodeKey instanceof Map ? stepNumByNodeKey.get(nKey) : 0) || 0;
      const sourceTag = opt.source === "ai-agent" ? "AI 에이전트 도출" : "스키마 자동 감지";
      const labelTitle = `${opt.title || opt.path} · ${sourceTag}`;
      if (optionNotesBySource instanceof Map && stepNum) {
        const prev = optionNotesBySource.get(nKey);
        const shortTitle = opt.title || opt.path;
        optionNotesBySource.set(nKey, prev ? `${prev}, ${shortTitle}` : `맞춤 옵션: ${shortTitle}`);
      }
      entries.push({
        stepOrder: stepNum || 999,
        html: configItemCardHtml({
          itemKey,
          stepAnchor: stepNum ? String(stepNum) : "",
          sourceNodeKey: stepNum ? nKey : "",
          targetDisplay: stepNum ? (isClone ? (resolveCloneTargetName(node, m) || node.name) : node.name) : "",
          title: labelTitle,
          subtitle: node.name,
          checked,
          deferredHint: opt.deferredHint || "백업 기본 형상으로 먼저 생성·적용하고 완료 후 Azure 포털에서 직접 확인·조정합니다",
          bodyHtml: `<label class="field"><span class="field-label">${esc(opt.title || "속성 값")} (<code>${esc(opt.path)}</code>)</span><input type="text" data-smart-dynopt="${esc(opt.id)}" value="${esc(curVal)}" placeholder="${esc(opt.suggestedValue || opt.currentValue || "적용할 값 입력")}" ${locked}></label><small class="field-hint">${esc(opt.reason || "")}${opt.currentValue ? ` · 백업 원본: ${esc(opt.currentValue)}` : ""}</small>`,
          locked,
          span2: true,
        }),
      });
    }
    return entries;
  }

  restorePropertyFields(locked, {
    stepNumByNodeKey = null,
    optionNotesBySource = null,
    optionsByStepNum = null,
    asFlatList = false,
  } = {}) {
    const { chosen, topChosen } = this.relatedContext();
    if (!topChosen.length || this.model.mode === "clone") return "";
    const m = this.model;
    const deferredMap = m.deferredPortal || {};
    const bindings = m.referenceBindings || {};
    const smartIps = m.smartPrivateIps || {};
    const smartDns = m.smartDnsLabels || {};
    const smartPoolIps = m.smartPoolIps || {};
    const smartAgwPools = m.smartAgwPools || {};
    const entries = [];
    const stepMeta = (node) => {
      if (!node || !(stepNumByNodeKey instanceof Map)) {
        return { stepOrder: 999, stepAnchor: "", sourceNodeKey: "", targetDisplay: "" };
      }
      const nKey = key(node.id);
      const stepNum = stepNumByNodeKey.get(nKey);
      if (!stepNum) return { stepOrder: 999, stepAnchor: "", sourceNodeKey: nKey, targetDisplay: "" };
      return {
        stepOrder: stepNum,
        stepAnchor: String(stepNum),
        sourceNodeKey: nKey,
        targetDisplay: node.name,
      };
    };
    const recordNote = (nodeKey, label) => {
      if (!(optionNotesBySource instanceof Map) || !nodeKey) return;
      const prev = optionNotesBySource.get(nodeKey);
      optionNotesBySource.set(nodeKey, prev ? `${prev}, ${label}` : `맞춤 옵션: ${label}`);
    };

    if (m.mode === "update" && this.state?.current) {
      for (const node of topChosen) {
        const liveGwIps = this.state.current[key(node.id)]?.raw?.properties?.gatewayIPConfigurations;
        if (!Array.isArray(liveGwIps)) continue;
        for (const gwSub of node.cloneHints?.gatewaySubnets || []) {
          const liveMatch = liveGwIps.find((item) => key(item?.name || "") === key(gwSub.name));
          const liveSubId = liveMatch?.properties?.subnet?.id;
          if (liveSubId && gwSub.subnetId && key(liveSubId) !== key(gwSub.subnetId)) {
            const itemKey = `subnet:${key(node.id)}::${key(gwSub.name)}`;
            const checked = !deferredMap[itemKey];
            const curBound = bindings[key(gwSub.subnetId)] || "";
            const meta = stepMeta(node);
            recordNote(meta.sourceNodeKey, `게이트웨이 서브넷(${gwSub.name})`);
            entries.push({
              stepOrder: meta.stepOrder,
              html: configItemCardHtml({
                itemKey,
                ...meta,
                title: `게이트웨이 서브넷 충돌 해소 (${gwSub.name})`,
                subtitle: node.name,
                checked,
                deferredHint: `현재 연결된 서브넷(${shortNetworkPath(liveSubId)})을 그대로 유지해 중단 없이 복원합니다 · 완료 후 포털에서 확인`,
                bodyHtml: `<label class="field"><span class="field-label">연결할 서브넷 ARM ID</span><input type="text" data-smart-binding-custom="${esc(gwSub.subnetId)}" value="${esc(curBound)}" placeholder="${esc(liveSubId)}" ${locked}></label><div class="sample-bar"><button type="button" class="sample-chip" data-sample-field="referenceBindings" data-sample-key="${esc(key(gwSub.subnetId))}" data-sample-value="${esc(liveSubId)}" ${locked}>현재 서브넷 유지: ${esc(shortNetworkPath(liveSubId))}</button></div><small class="field-hint">백업 서브넷(${esc(shortNetworkPath(gwSub.subnetId))})과 현재 서브넷이 다릅니다.</small>`,
                locked,
                span2: true,
              }),
            });
          }
        }
      }
    }

    if (m.mode === "create") {
      for (const node of topChosen) {
        for (const fe of node.cloneHints?.staticFrontends || []) {
          const ipKey = `${key(node.id)}::${key(fe.name)}`;
          const itemKey = `ip:${ipKey}`;
          const checked = !deferredMap[itemKey];
          const meta = stepMeta(node);
          recordNote(meta.sourceNodeKey, `정적 사설 IP(${fe.name})`);
          entries.push({
            stepOrder: meta.stepOrder,
            html: configItemCardHtml({
              itemKey,
              ...meta,
              title: `사설 프런트엔드 정적 IP (${fe.name})`,
              subtitle: node.name,
              checked,
              deferredHint: fe.requiresStatic
                ? "충돌 없는 임시 정적 사설 IP로 먼저 재생성합니다 · 완료 후 포털(프런트엔드 IP 구성)에서 변경"
                : "동적(Dynamic) 사설 IP 배정으로 먼저 재생성합니다 · 완료 후 포털(프런트엔드 IP 구성)에서 변경",
              bodyHtml: `<label class="field"><span class="field-label">복원할 정적 사설 IP</span><input type="text" data-smart-ip="${esc(ipKey)}" value="${esc(smartIps[ipKey] ?? "")}" placeholder="${esc(`백업 원본: ${fe.privateIPAddress}`)}" ${locked}></label><small class="field-hint">비워 두면 백업 시점 사설 IP(${esc(fe.privateIPAddress)})로 재생성합니다.</small>`,
              locked,
            }),
          });
        }
        if (node.cloneHints?.dnsLabel) {
          const baseDns = node.cloneHints.dnsLabel;
          const itemKey = `dns:${key(node.id)}`;
          const checked = !deferredMap[itemKey];
          const meta = stepMeta(node);
          recordNote(meta.sourceNodeKey, "공용 IP DNS 레이블");
          entries.push({
            stepOrder: meta.stepOrder,
            html: configItemCardHtml({
              itemKey,
              ...meta,
              title: "공용 IP DNS 도메인 레이블",
              subtitle: node.name,
              checked,
              deferredHint: "DNS 이름 레이블 없이 공용 IP를 먼저 재생성합니다 · 완료 후 포털(구성)에서 설정",
              bodyHtml: `<label class="field"><span class="field-label">복원할 DNS 도메인 레이블</span><input type="text" data-smart-dns="${esc(node.id)}" maxlength="63" value="${esc(smartDns[key(node.id)] ?? "")}" placeholder="${esc(`백업 원본: ${baseDns}`)}" ${locked}></label><small class="field-hint">비워 두면 백업 시점 DNS 레이블(${esc(baseDns)})로 재생성합니다.</small>`,
              locked,
            }),
          });
        }
      }
    }

    for (const node of topChosen) {
      for (const pool of node.cloneHints?.backendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const itemKey = `lbpool:${pKey}`;
        const checked = !deferredMap[itemKey];
        const deferredHint = m.mode === "update"
          ? "현재 연결된 백엔드 풀 멤버를 그대로 유지하고 나머지 설정만 복원합니다 · 완료 후 포털(백엔드 풀)에서 조정"
          : "빈 백엔드 풀로 먼저 재생성합니다 · 완료 후 포털(백엔드 풀)에서 VM·NIC 또는 IP 직접 연결";
        const bodyHtml = m.mode === "update"
          ? `<small class="field-hint">백업 시점 사설 IP 멤버(${esc((pool.sampleIps || []).join(", ") || `${pool.ipCount}개`)})로 복원합니다${pool.nicCount ? ` (NIC 연결 ${pool.nicCount}개는 NIC 소유여서 유지)` : ""}.</small>`
          : `<label class="field"><span class="field-label">재생성할 백엔드 사설 IP (쉼표 구분)</span><input type="text" data-smart-pool-ip="${esc(pKey)}" value="${esc(smartPoolIps[pKey] ?? "")}" placeholder="${esc((pool.sampleIps || []).join(", ") || pool.suggestedPlaceholderIp || "예: 10.0.1.4")}" ${locked}></label><small class="field-hint">${pool.nicCount ? `원본 NIC 멤버 ${pool.nicCount}개는 VM NIC에서 소유합니다. IP로 지정하거나 체크를 해제해 포털에서 연결하세요.` : `백업 원본: ${esc((pool.sampleIps || []).join(", ") || "없음")}`}</small>`;
        const childPoolNode = chosen.find((c) => c.parentId && key(c.parentId) === key(node.id) && key(c.name) === key(pool.name));
        const meta = childPoolNode && stepNumByNodeKey?.has(key(childPoolNode.id))
          ? { stepOrder: stepNumByNodeKey.get(key(childPoolNode.id)), stepAnchor: String(stepNumByNodeKey.get(key(childPoolNode.id))), sourceNodeKey: key(node.id), targetDisplay: `${node.name} / ${pool.name}` }
          : stepMeta(node);
        recordNote(childPoolNode ? key(childPoolNode.id) : meta.sourceNodeKey, `백엔드 풀(${pool.name})`);
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: `Load Balancer 백엔드 풀 (${pool.name})`,
            subtitle: node.name,
            checked,
            deferredHint,
            bodyHtml,
            locked,
            span2: m.mode === "create",
          }),
        });
      }
      for (const pool of node.cloneHints?.agwBackendPools || []) {
        const pKey = `${key(node.id)}::${key(pool.name)}`;
        const itemKey = `agwpool:${pKey}`;
        const checked = !deferredMap[itemKey];
        const currentVal = smartAgwPools[pKey] ?? (pool.targets || []).join(", ");
        const deferredHint = m.mode === "update"
          ? "현재 게이트웨이에 연결된 백엔드 대상 주소를 그대로 유지합니다 · 완료 후 포털(백엔드 풀)에서 직접 조정"
          : "빈 백엔드 풀로 먼저 재생성합니다 · 완료 후 포털(백엔드 풀)에서 대상 IP·FQDN 직접 입력";
        const meta = stepMeta(node);
        recordNote(meta.sourceNodeKey, `백엔드 풀(${pool.name})`);
        entries.push({
          stepOrder: meta.stepOrder,
          html: configItemCardHtml({
            itemKey,
            ...meta,
            title: `Application Gateway 백엔드 풀 (${pool.name})`,
            subtitle: node.name,
            checked,
            deferredHint,
            bodyHtml: `<label class="field"><span class="field-label">복원할 대상 백엔드 IP · FQDN (쉼표 구분)</span><input type="text" data-smart-agw-pool="${esc(pKey)}" value="${esc(currentVal)}" placeholder="예: 10.1.0.5, api.contoso.com" ${locked}></label><small class="field-hint">백업 원본 대상: ${esc((pool.targets || []).join(", ") || "없음")}</small>`,
            locked,
            span2: true,
          }),
        });
      }
    }

    for (const pfxEntry of this.pfxCertificateEntries(topChosen, locked, { stepNumByNodeKey, optionNotesBySource })) {
      entries.push(pfxEntry);
    }
    for (const dynEntry of this.dynamicOptionEntries(chosen, locked, { stepNumByNodeKey, optionNotesBySource })) {
      entries.push(dynEntry);
    }
    if (!entries.length) return "";
    if (stepNumByNodeKey instanceof Map) {
      entries.sort((a, b) => a.stepOrder - b.stepOrder);
    }
    if (optionsByStepNum instanceof Map) {
      const fallbackStep = stepNumByNodeKey instanceof Map && stepNumByNodeKey.size
        ? Math.min(...stepNumByNodeKey.values())
        : 1;
      for (const entry of entries) {
        const bucketKey = entry.stepOrder && entry.stepOrder !== 999 ? entry.stepOrder : fallbackStep;
        const bucket = optionsByStepNum.get(bucketKey) || [];
        bucket.push(entry.html);
        optionsByStepNum.set(bucketKey, bucket);
      }
    }
    const inner = entries.map((e) => e.html).join("");
    return asFlatList ? `<div class="plan-option-list">${inner}</div>` : `<div class="smart-clone-grid">${inner}</div>`;
  }

  overrideSampleBar(locked) {
    const { topChosen } = this.relatedContext();
    if (!topChosen.length) return "";
    const samples = [];
    const pipNode = topChosen.find((node) => node.resourceType === "microsoft.network/publicipaddresses");
    if (pipNode) {
      samples.push({
        label: `Azure Policy ipTags (${pipNode.name})`,
        line: `${pipNode.name} properties.ipTags=[{"ipTagType":"FirstPartyUsage","tag":"/Unprivileged"}]`,
      });
    }
    samples.push({
      label: `태그 추가 (${topChosen[0].name})`,
      line: `${topChosen[0].name} tags.environment="${this.model.mode === "clone" ? "clone" : "restored"}"`,
    });
    return `<div class="sample-bar">${samples.map((s) => `<button type="button" class="sample-chip" data-sample-override="${esc(s.line)}" ${locked}>${esc(s.label)}</button>`).join("")}</div>`;
  }

  advancedOptionsDrawer(locked, { omitExtraBundle = false } = {}) {
    const m = this.model;
    const isClone = m.mode === "clone";
    const { topChosen } = this.relatedContext();
    const smartNames = m.smartNames || {};

    const renameFields = isClone && m.cloneNameMode !== "direct" && topChosen.length
      ? topChosen.map((node) => `<label class="field"><span class="field-label">개별 이름 (${esc(node.name)})</span><input type="text" data-smart-name="${esc(node.id)}" maxlength="80" value="${esc(smartNames[key(node.id)] || "")}" placeholder="${esc(resolveCloneTargetName(node, { ...m, smartNames: {} }) || node.name)}" ${locked}></label>`).join("")
      : "";

    const immutableField = !this.embedded && m.mode === "update"
      ? `<div class="field field-span-2"><span class="field-label">불변·충돌 속성 처리</span><div class="segmented-choices" role="group" aria-label="불변 및 충돌 속성 처리 방식"><button type="button" class="segmented-choice ${m.immutableConflict !== "block" ? "active" : ""}" data-immutable-choice="keep-current" aria-pressed="${m.immutableConflict !== "block"}" ${locked}>가능한 속성 복원 · 불변 항목 현재 값 유지 (권장)</button><button type="button" class="segmented-choice ${m.immutableConflict === "block" ? "active" : ""}" data-immutable-choice="block" aria-pressed="${m.immutableConflict === "block"}" ${locked}>불변·충돌 차이 시 중단</button></div></div>`
      : "";

    const extraBundleSection = !omitExtraBundle && this.embedded && this.graph?.nodes
      ? (() => {
          const bar = this.extraBundleBarHtml(locked);
          if (!bar) return "";
          return `<div class="advanced-subsection"><span class="field-label">같은 백업 시점의 다른 리소스 함께 묶기</span>${bar}</div>`;
        })()
      : "";

    const hasAdvancedEdits = Boolean(
      m.overridesText
      || m.ticket
      || m.reason
      || (!this.embedded && m.immutableConflict === "block")
      || (!omitExtraBundle && this.extraBundleContext().extraSelectedNodes.length > 0)
      || Object.values(smartNames).some((v) => String(v || "").trim()),
    );

    return `<details class="advanced-overrides" ${hasAdvancedEdits ? "open" : ""}>
      <summary>${isClone ? "고급 설정 (개별 이름 · 정책 태그 · 감사 메모)" : "고급 설정 (수동 속성 · 감사 메모)"}</summary>
      <div class="advanced-body">
        ${renameFields || immutableField
          ? `<div class="smart-clone-grid">${immutableField}${renameFields}</div>`
          : ""}
        <div class="plan-fields-grid">
          <label class="field"><span class="field-label">감사 티켓 (선택)</span><input type="text" id="bundle-ticket" maxlength="80" value="${esc(m.ticket)}" placeholder="비워 두면 자동 기록 (예: CHG-101)" ${locked}></label>
          <label class="field"><span class="field-label">작업 메모 (선택)</span><input type="text" id="bundle-reason" maxlength="500" value="${esc(m.reason)}" placeholder="로그에 남길 메모" ${locked}></label>
        </div>
        <div class="field"><label for="bundle-overrides" class="field-label">고급 속성 직접 지정 (선택 · 한 줄에 “자원이름 경로=값”)</label><textarea id="bundle-overrides" rows="2" spellcheck="false" placeholder="pip-web properties.ipTags=[{&quot;ipTagType&quot;:&quot;FirstPartyUsage&quot;:&quot;/Unprivileged&quot;}]" ${locked}>${esc(m.overridesText)}</textarea>${this.overrideSampleBar(locked)}</div>
        ${extraBundleSection}
      </div>
    </details>`;
  }

  setTarget(subscription, group) {
    const current = this.targets?.currentSubscription || "";
    const other = subscription && subscription.toLowerCase() !== current.toLowerCase();
    this.model.targetSubscription = group || other ? subscription : "";
    this.model.targetGroup = group;
    this.syncCloneConstraints();
    this.invalidate();
  }

  settingsFormHtml(locked) {
    const m = this.model;
    const clone = m.mode === "clone";
    const modeSelector = this.intent === "clone" || this.intent === "restore"
      ? ""
      : `<fieldset class="restore-choice"><legend>적용 방식</legend><label><input type="radio" name="bundle-mode" value="create" ${m.mode === "create" ? "checked" : ""} ${locked}>부재 자원 재생성</label><label><input type="radio" name="bundle-mode" value="update" ${m.mode === "update" ? "checked" : ""} ${locked}>기존 자원 업데이트</label><label><input type="radio" name="bundle-mode" value="clone" ${m.mode === "clone" ? "checked" : ""} ${locked}>독립 설정 복제</label></fieldset>`;
    return `${modeSelector}${clone ? `${this.targetFields(locked, { includePrefix: false })}${this.smartCloneFields(locked, { prependHtml: this.prefixFieldHtml(locked) })}` : `${this.restoreConfigControlsHtml(locked)}${this.restorePropertyFields(locked)}`}${this.advancedOptionsDrawer(locked)}`;
  }

  planDraftHtml(locked) {
    const m = this.model;
    const clone = m.mode === "clone";
    const { chosen, topChosen, relatedEdges } = this.relatedContext();
    const directIds = new Set((m.selected || []).map(key));
    const edgeByTarget = new Map(relatedEdges.map((edge) => [key(edge.to), edge]));
    const tableHtml = topChosen.length
      ? `<div class="table-scroll plan-table-wrap">
          <table class="plan-table" aria-label="${clone ? "생성될 복제 리소스 목록" : "복원 적용 대상 목록"}">
            <thead>
              <tr>
                <th>${clone ? "원본 → 생성될 리소스" : "대상 리소스"}</th>
                <th class="plan-col-op">역할 · 처리</th>
              </tr>
            </thead>
            <tbody>
              ${topChosen.map((node) => {
                const childCount = chosen.filter((c) => c.parentId && key(c.parentId) === key(node.id)).length;
                if (clone) {
                  const targetName = resolveCloneTargetName(node, m) || "—";
                  const relEdge = edgeByTarget.get(key(node.id));
                  const roleText = directIds.has(key(node.id))
                    ? (childCount ? `주 리소스 · 하위 ${childCount}개` : "주 리소스")
                    : (relEdge?.relation === "required" || relEdge?.relationClass === "exclusive" ? "전용 동반" : "연관 포함");
                  return `<tr title="${esc(node.id)}"><td><span class="plan-item-mapping">${esc(node.name)} ${icon("arrow")} <strong data-preview-for="${esc(key(node.id))}">${esc(targetName)}</strong></span></td><td class="plan-col-op"><span class="relation-label">${esc(roleText)}</span></td></tr>`;
                }
                const actionText = m.mode === "create"
                  ? "삭제 리소스 재생성"
                  : (directIds.has(key(node.id)) ? "기존 설정 업데이트" : "동반 업데이트");
                return `<tr title="${esc(node.id)}"><td><span class="plan-item-mapping"><strong>${esc(node.name)}</strong>${childCount ? `<small class="muted">하위 ${childCount}개 포함</small>` : ""}</span></td><td class="plan-col-op"><span class="relation-label">${esc(actionText)}</span></td></tr>`;
              }).join("")}
            </tbody>
          </table>
        </div>`
      : "";
    const ids = new Set(chosen.map((node) => key(node.id)));
    const hasAddresses = (this.graph?.addresses || []).some((addr) => ids.has(key(addr.from)));
    const gatewayWithAddresses = clone && hasAddresses && topChosen.some((node) => node.resourceType === "microsoft.network/applicationgateways");
    const noteText = clone
      ? (gatewayWithAddresses
          ? "원본은 변경하지 않으며, 생성 후 원본 백엔드 주소로 상태 프로브가 연결됩니다."
          : "원본은 변경하지 않습니다. 3단계 옵션을 확인한 뒤 계획을 생성하세요.")
      : (m.mode === "create"
          ? "부재가 확인된 리소스를 원래 위치·이름으로 재생성합니다."
          : "적용 직전 현재 상태를 안전 백업으로 먼저 보관합니다.");
    return `<div class="plan-draft plan-subsection">
      <div class="plan-subsection-head">
        <div class="plan-subsection-title-group">
          <h3 class="plan-subsection-title">${clone ? "예상 복제 리소스" : "예상 복원 대상"}</h3>
          <span class="count-pill">${topChosen.length}개</span>
        </div>
      </div>
      ${tableHtml}
      <p class="plan-draft-note">${esc(noteText)}</p>
      <div class="plan-review-trigger">
        <button class="button primary" type="button" data-bundle="review" ${locked}>${icon("shield")}${clone ? "복제 계획 검토" : "복원 계획 검토"}</button>
        <small class="field-hint" data-gate="review" role="status"></small>
      </div>
    </div>`;
  }

  planBodyHtml(locked) {
    const m = this.model, plan = m.plan;
    const clone = m.mode === "clone";
    if (!plan) return this.planDraftHtml(locked);
    const showDest = Boolean(clone && plan.target && (m.targetGroup || this.isCrossSubscription() || !this.embedded));
    const hasAgentSteps = Boolean(plan.agentPlan && Array.isArray(plan.agentPlan.steps) && plan.agentPlan.steps.length);
    const agentCardHtml = plan.agentPlan
      ? renderAgentPlanCard(plan.agentPlan, {
          esc,
          icon,
          formatTime: (val) => this.time(val),
          actions: plan.actions || [],
          clone,
        })
      : "";
    const fallbackActionTable = hasAgentSteps
      ? ""
      : `<div class="plan-subsection">
          <div class="plan-subsection-head">
            <div class="plan-subsection-title-group">
              <h3 class="plan-subsection-title">${clone ? "생성될 리소스" : "적용 대상 리소스"}</h3>
              <span class="count-pill">${plan.actions.length}개</span>
            </div>
          </div>
          <div class="table-scroll plan-table-wrap">
            <table class="plan-table" aria-label="${clone ? "생성될 리소스 목록" : "적용 대상 리소스 목록"}">
              <thead>
                <tr>
                  <th class="plan-col-step">순서</th>
                  <th>${clone ? "원본 → 대상 리소스" : "대상 리소스"}</th>
                  <th class="plan-col-op">작업</th>
                </tr>
              </thead>
              <tbody>
                ${plan.actions.map((action, idx) => {
                  const srcName = String(action.sourceResourceId || action.resourceId || "").split("/").at(-1);
                  const label = clone && srcName && srcName !== action.name ? `${esc(srcName)} ${icon("arrow")} <strong>${esc(action.name)}</strong>` : `<strong>${esc(action.name)}</strong>`;
                  return `<tr title="${esc(action.resourceId)}"><td class="plan-col-step"><span class="agent-step-num">${idx + 1}</span></td><td><span class="plan-item-mapping">${label}</span></td><td class="plan-col-op"><span class="relation-label">${action.wasPresent ? "업데이트" : "생성"}</span></td></tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        </div>`;
    return `<div class="bundle-plan">
      ${this.embedded ? "" : `<h3>${icon("layers")}${clone ? `복제 계획 · ${plan.actions.length}개 리소스 생성` : `복원 계획 · ${plan.actions.length}개 리소스 적용`}</h3>`}
      ${showDest ? `<p class="clone-destination">${icon("arrow")}대상 위치 · ${esc(plan.target.subscriptionName)} / <b>${esc(plan.target.resourceGroup)}</b></p>` : ""}
      ${agentCardHtml}
      ${fallbackActionTable}
      ${adjustmentList(plan)}
      <div class="plan-approval-footer">
        <small class="plan-expiry-note">유효 시각 ${this.time(plan.expiresAt)} · 중간 실패 시 자동 롤백하지 않으며 안전 백업이 보존됩니다.</small>
        ${clone ? "" : `<label class="check-label"><input id="bundle-approve" type="checkbox" ${m.approved ? "checked" : ""} ${locked}>복원 전 현재 상태를 안전 백업으로 먼저 보관하고, 위 계획대로 실제 리소스를 복원합니다.</label>`}
        <div class="plan-execute-row">
          <button class="button primary" type="button" data-bundle="execute" disabled>${icon(clone ? "layers" : "restore")}${clone ? "복제 실행" : "안전 백업 후 복원"}</button>
          <button class="button ghost small" type="button" data-bundle="review" ${locked}>${icon("refresh")}다시 검토</button>
          <small class="field-hint" data-gate="execute" role="status"></small>
        </div>
      </div>
    </div>`;
  }

  syncStep3HeaderInPlace() {
    if (!this.embedded || !this.root?.querySelector) return;
    const step3 = this.root.querySelector(".restore-unified-pane");
    if (!step3) return;
    const stepInfo = this.unifiedStepSummaryInfo();
    const step3Expanded = this.isStep3Expanded();
    if (step3.dataset) step3.dataset.stepState = stepInfo.state;
    step3.classList?.toggle?.("is-completed", stepInfo.state === "completed");
    step3.classList?.toggle?.("is-active", stepInfo.state === "active");
    step3.classList?.toggle?.("is-open", step3Expanded);
    step3.classList?.toggle?.("is-collapsed", !step3Expanded);
    const summaryEl = step3.querySelector?.("#restore-step-summary-3");
    if (summaryEl) {
      summaryEl.innerHTML = stepInfo.summaryHtml;
      summaryEl.setAttribute?.("title", stepInfo.summaryText);
    }
    const badgeEl = step3.querySelector?.(".restore-step-meta .side-badge");
    if (badgeEl) {
      badgeEl.className = `side-badge ${stepInfo.badgeClass}`;
      badgeEl.textContent = stepInfo.badgeText;
    }
    const numEl = step3.querySelector?.(".restore-step-num");
    if (numEl) numEl.innerHTML = stepInfo.state === "completed" ? icon("check") : "03";
  }

  syncPlanPaneAfterInput(hadPlan) {
    if (this.embedded) {
      this.syncStep3HeaderInPlace();
      if (hadPlan && !this.model.plan) {
        const locked = (this.model.busy || this.isJobRunning()) ? "disabled" : "";
        const orderedSteps = this.orderedPlanNodes();
        const statusSlot = this.root?.querySelector?.("#unified-plan-status-slot");
        if (statusSlot) {
          statusSlot.innerHTML = this.planStatusBadgeHtml();
        } else {
          const planZone = this.root?.querySelector?.("#unified-plan-zone");
          if (planZone && !planZone.querySelector?.("input, textarea, select")) {
            planZone.innerHTML = this.unifiedPlanZoneHtml(locked, orderedSteps);
          }
        }
        const adjZone = this.root?.querySelector?.("#unified-adjustments-zone");
        if (adjZone) adjZone.innerHTML = "";
        const footerZone = this.root?.querySelector?.("#unified-footer-zone");
        if (footerZone) {
          footerZone.innerHTML = this.unifiedFooterZoneHtml(locked);
        }
      }
    } else if (!this.model.plan) {
      this.root?.querySelector?.(".bundle-plan")?.remove();
    }
  }

  reviewForm(locked) {
    return `<div class="bundle-review">${this.settingsFormHtml(locked)}${this.planBodyHtml(locked)}</div>`;
  }

  diagnosticView() {
    const data = this.diagnostics;
    if (data.loading) return '<div class="operation-strip" role="status"><span class="spinner"></span>ARM backend health · 최근 24시간 WAF/접속 로그 조회</div>';
    if (data.error) return `<div class="notice error" role="alert">${esc(data.error)}</div>`;
    const servers = (data.health?.backendAddressPools || []).flatMap((pool) => (pool.backendHttpSettingsCollection || []).flatMap((settings) => (settings.servers || []).map((server) => ({ ...server, settings: settings.backendHttpSettings?.id?.split("/").at(-1) }))));
    const logs = data.logs?.logs || [];
    return `<section class="gateway-diagnostics"><div class="workbench-section-title"><h2>${icon("pulse")}현재 백엔드 / WAF·접속 로그</h2><span>${this.time(data.observedAt)} · 24h WAF 차단 우선 100 / 접속 최신 100</span></div><div class="backend-health">${servers.map((server) => `<span class="${server.health === "Healthy" ? "backend-healthy" : "backend-unconfirmed"}" title="${esc(server.healthProbeLog)}">${icon(server.health === "Healthy" ? "check" : "alert")}<b>${esc(server.settings)} · ${esc(server.address)}</b>${esc(server.health)}</span>`).join("")}</div>${data.logs?.error ? `<div class="notice error" role="alert">Log Analytics 미확인 · ${esc(data.logs.error)}</div>` : logs.length ? `<div class="table-scroll"><table class="logs-table"><thead><tr><th>시각</th><th>원천</th><th>상태 / 규칙</th><th>메시지</th></tr></thead><tbody>${logs.map((row) => `<tr title="${esc(row.TransactionId)}"><td>${this.time(row.TimeGenerated)}</td><td>${esc(row.Category)}</td><td>${esc(row.Status)} ${esc(row.RuleId)}</td><td>${esc(row.Detail)}</td></tr>`).join("")}</tbody></table></div>` : '<p class="workbench-empty">최근 24시간에 수신된 진단 로그가 없습니다. 진단 설정·전송 지연·권한을 확인하세요. 정상 동작으로 판정하지 않습니다.</p>'}</section>`;
  }

  // Clone creates new resources and needs no confirmation; restore requires one explicit safety approval check.
  executeBlockedReason() {
    const m = this.model;
    if (this.isJobRunning()) return "서버 백그라운드에서 진행 중인 작업이 완료된 뒤 실행할 수 있습니다.";
    if (m.busy || !m.plan) return "";
    if (this.writeLocked?.()) return "최신 ARM 수집 상태를 확인 중이거나 지연되어 실행이 잠겨 있습니다. 상단 새로고침 후 실행하세요.";
    if (m.mode !== "clone" && !m.approved) {
      return "안전 백업 보관 및 실제 리소스 복원 확인란을 선택하세요.";
    }
    return "";
  }

  executeBlocked() {
    const m = this.model;
    if (m.busy || this.isJobRunning() || !m.plan) return true;
    return Boolean(this.executeBlockedReason());
  }

  updateGates() {
    const allMatches = (sel) => {
      if (typeof this.root?.querySelectorAll === "function") {
        const list = [...this.root.querySelectorAll(sel)];
        if (list.length) return list;
      }
      const one = this.root?.querySelector?.(sel);
      return one ? [one] : [];
    };
    const reviews = allMatches('[data-bundle="review"]');
    const reviewHints = allMatches('[data-gate="review"]');
    if (reviews.length) {
      try {
        const { subnetLookup } = this.networkLookup();
        bundleReviewInput(this.model, this.graph, subnetLookup);
        const runningMsg = this.isJobRunning() ? "서버 백그라운드 작업이 진행 중입니다." : "";
        for (const review of reviews) {
          review.disabled = this.model.busy || this.isJobRunning();
          review.title = runningMsg;
        }
        for (const reviewHint of reviewHints) {
          if (!reviews.includes(reviewHint)) reviewHint.textContent = runningMsg;
        }
      } catch (error) {
        for (const review of reviews) {
          review.disabled = true;
          review.title = error.message;
        }
        for (const reviewHint of reviewHints) {
          if (!reviews.includes(reviewHint)) reviewHint.textContent = `입력 확인 · ${error.message}`;
        }
      }
    }
    const executeHints = allMatches('[data-gate="execute"]');
    const executes = allMatches('[data-bundle="execute"]');
    const execReason = this.executeBlockedReason();
    for (const executeHint of executeHints) {
      if (!executes.includes(executeHint)) executeHint.textContent = execReason;
    }
    for (const execute of executes) {
      execute.disabled = this.executeBlocked();
      execute.title = execReason;
    }
  }

  refreshClonePreviewChips() {
    if (!this.graph || !this.root?.querySelectorAll) return;
    for (const node of this.graph.nodes) {
      if (node.parentId) continue;
      const nKey = key(node.id);
      const targetName = resolveCloneTargetName(node, this.model);
      for (const chip of this.root.querySelectorAll("[data-preview-for]")) {
        if (chip.dataset.previewFor === nKey) chip.textContent = targetName || "—";
      }
      for (const optLabel of this.root.querySelectorAll("[data-option-name-for]")) {
        if (optLabel.dataset.optionNameFor === nKey) optLabel.textContent = targetName || node.name;
      }
      for (const fqdnEl of this.root.querySelectorAll("[data-fqdn-preview-for]")) {
        if (fqdnEl.dataset.fqdnPreviewFor === nKey) {
          const sfx = fqdnEl.dataset.fqdnSuffix || "";
          fqdnEl.textContent = `${targetName || node.name}${sfx}`;
        }
      }
      if (node.cloneHints?.dnsLabel && this.autoPrefilledDns?.has(nKey)) {
        const nextDns = suggestCloneDnsLabel(node.cloneHints.dnsLabel, this.model, targetName, node.name);
        if (nextDns) {
          this.model.smartDnsLabels[nKey] = nextDns;
          this.autoPrefilledDns.set(nKey, nextDns);
          const dnsInput = [...this.root.querySelectorAll("[data-smart-dns]")].find((el) => key(el.dataset.smartDns) === nKey);
          if (dnsInput) dnsInput.value = nextDns;
        }
      }
    }
  }

  input(event) {
    if (this.model.busy) return;
    const target = event.target;
    const hadPlan = Boolean(this.model.plan);
    if (target.id === "clone-scenario-prompt" || target.id === "clone-scenario-prefix") {
      if (target.id === "clone-scenario-prompt") this.model.cloneScenarioPrompt = target.value;
      else {
        this.model.cloneScenarioInputs ||= {};
        this.model.cloneScenarioInputs.addressPrefix = target.value;
      }
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.directName) {
      this.model.directNames ||= {};
      this.autoPrefilledDirectNames ||= new Map();
      const editedKey = key(target.dataset.directName);
      this.model.directNames[editedKey] = target.value;
      const directIds = new Set((this.model.selected || []).map(key));
      if (directIds.has(editedKey)) {
        const { topChosen } = this.relatedContext();
        const primaryNodes = topChosen.filter((n) => directIds.has(key(n.id)));
        if (primaryNodes.length === 1) {
          const primaryNode = primaryNodes[0];
          for (const comp of topChosen) {
            if (directIds.has(key(comp.id))) continue;
            const compKey = key(comp.id);
            const curComp = this.model.directNames[compKey];
            if (curComp === undefined || this.autoPrefilledDirectNames.get(compKey) === curComp) {
              const nextComp = deriveCompanionDirectName(comp, target.value, primaryNode);
              this.model.directNames[compKey] = nextComp;
              this.autoPrefilledDirectNames.set(compKey, nextComp);
              const compInput = [...(this.root.querySelectorAll?.("[data-direct-name]") || [])].find((el) => key(el.dataset.directName) === compKey);
              if (compInput) compInput.value = nextComp;
            }
          }
        }
      } else {
        this.autoPrefilledDirectNames.delete(editedKey);
      }
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.refreshClonePreviewChips();
      this.updateGates();
      return;
    }
    if (target.dataset?.smartName) {
      this.model.smartNames ||= {};
      this.model.smartNames[key(target.dataset.smartName)] = target.value;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.refreshClonePreviewChips();
      this.updateGates();
      return;
    }
    if (target.dataset?.smartDns) {
      this.model.smartDnsLabels ||= {};
      const dKey = key(target.dataset.smartDns);
      this.model.smartDnsLabels[dKey] = target.value;
      this.autoPrefilledDns?.delete(dKey);
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartIp) {
      this.model.smartPrivateIps ||= {};
      this.model.smartPrivateIps[target.dataset.smartIp] = target.value;
      this.autoPrefilledIps?.delete(target.dataset.smartIp);
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartPoolIp) {
      this.model.smartPoolIps ||= {};
      this.model.smartPoolIps[target.dataset.smartPoolIp] = target.value;
      this.autoPrefilledPools?.delete(target.dataset.smartPoolIp);
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartAgwPool) {
      this.model.smartAgwPools ||= {};
      const pKey = target.dataset.smartAgwPool;
      this.model.smartAgwPools[pKey] = target.value;
      this.autoPrefilledAgwPools?.delete(pKey);
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartKv) {
      this.model.smartKeyVaultCerts ||= {};
      this.model.smartKeyVaultCerts[target.dataset.smartKv] = target.value;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartAksNrg) {
      this.model.smartAksNodeRgs ||= {};
      this.model.smartAksNodeRgs[key(target.dataset.smartAksNrg)] = target.value;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartDynopt) {
      this.model.smartDynamicOptions ||= {};
      this.model.smartDynamicOptions[target.dataset.smartDynopt] = target.value;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    if (target.dataset?.smartBindingCustom) {
      this.model.referenceBindings ||= {};
      this.model.referenceBindings[key(target.dataset.smartBindingCustom)] = target.value;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.updateGates();
      return;
    }
    const names = {
      "bundle-ticket": "ticket",
      "bundle-reason": "reason",
      "bundle-prefix": "clonePrefix",
      "bundle-suffix": "cloneSuffix",
      "bundle-sequence": "cloneSequence",
      "bundle-overrides": "overridesText",
      "bundle-query": "query",
    };
    const name = names[target.id];
    if (!name) return;
    this.model[name] = target.value;
    if (["ticket", "reason", "clonePrefix", "cloneSuffix", "cloneSequence", "overridesText"].includes(name)) this.invalidate();
    if (name === "query") {
      const start = target.selectionStart; this.render();
      const input = this.root.querySelector("#bundle-query"); input.focus(); input.setSelectionRange(start, start);
    } else {
      this.syncPlanPaneAfterInput(hadPlan);
      if (["clonePrefix", "cloneSuffix", "cloneSequence"].includes(name)) this.refreshClonePreviewChips();
      this.updateGates();
    }
  }

  async change(event) {
    const target = event.target, m = this.model;
    if (m.busy || this.isJobRunning()) return;
    if (target.id === "bundle-related" || target.dataset.bundleRelated || target.dataset.shareableMode
        || target.dataset.restoreCompanion || target.id === "bundle-pool-mode"
        || target.dataset.deferToggle?.startsWith("companion:")) {
      if (m.mode === "clone" && m.cloneScenarioId && m.cloneScenarioId !== "custom") m.cloneScenarioId = "current-options";
    }
    if (target.name === "clone-scenario") {
      m.cloneScenarioId = target.value;
      m.error = "";
      m.result = null;
      const scenario = (m.cloneScenarioCatalogs?.[0]?.scenarios || []).find((s) => s.id === target.value);
      if (typeof scenario?.effects?.includeRelated === "boolean") {
        m.includeRelated = scenario.effects.includeRelated;
        m.excludedRelated = [];
      }
      if (scenario?.effects?.backendPoolMode) m.backendPoolMode = scenario.effects.backendPoolMode;
      this.syncCloneConstraints();
      this.invalidate();
      this.render();
      this.root.querySelector(`[name="clone-scenario"][value="${m.cloneScenarioId}"]`)?.focus({ preventScroll: true });
      return;
    }
    if (target.dataset.deferToggle) {
      const itemKey = target.dataset.deferToggle;
      m.deferredPortal ||= {};
      m.configuredCerts ||= {};
      const checked = Boolean(target.checked);
      if (itemKey.startsWith("companion:")) {
        const compIdKey = itemKey.slice("companion:".length);
        const { relatedEdges } = this.relatedContext();
        const matchedEdge = relatedEdges.find((e) => key(e.to) === compIdKey);
        const compId = matchedEdge?.to || compIdKey;
        m.includeRelated = true;
        if (checked) {
          delete m.deferredPortal[itemKey];
          m.excludedRelated = (m.excludedRelated || []).filter((item) => key(item) !== compIdKey);
        } else {
          m.deferredPortal[itemKey] = true;
          m.excludedRelated = [...new Set([...(m.excludedRelated || []), compId])];
        }
      } else {
        if (checked) {
          delete m.deferredPortal[itemKey];
          if (itemKey.startsWith("cert:")) m.configuredCerts[itemKey.slice("cert:".length)] = true;
          if (itemKey.startsWith("lbpool:") && m.backendPoolMode === "empty") m.backendPoolMode = "placeholder";
        } else {
          m.deferredPortal[itemKey] = true;
          if (itemKey.startsWith("cert:")) m.configuredCerts[itemKey.slice("cert:".length)] = false;
        }
      }
      this.invalidate();
      this.render();
      [...this.root.querySelectorAll("[data-defer-toggle]")].find((input) => input.dataset.deferToggle === itemKey)?.focus({ preventScroll: true });
      return;
    }
    if (target.dataset.bundleSelect) {
      m.selected = target.checked ? [...m.selected, target.dataset.bundleSelect] : m.selected.filter((id) => key(id) !== key(target.dataset.bundleSelect));
      this.invalidate(); this.render();
      [...this.root.querySelectorAll("[data-bundle-select]")].find((input) => input.dataset.bundleSelect === target.dataset.bundleSelect)?.focus({ preventScroll: true });
    }
    if (target.id === "bundle-source") { m.runId = target.value; m.result = null; m.error = ""; this.invalidate(); await this.load(); }
    if (target.id === "bundle-related") { m.includeRelated = target.checked; this.invalidate(); this.render(); this.root.querySelector("#bundle-related")?.focus(); }
    if (target.dataset.bundleRelated) {
      const id = target.dataset.bundleRelated;
      m.excludedRelated = target.checked ? m.excludedRelated.filter((item) => key(item) !== key(id)) : [...m.excludedRelated, id];
      this.invalidate(); this.render();
      [...this.root.querySelectorAll("[data-bundle-related]")].find((input) => input.dataset.bundleRelated === id)?.focus({ preventScroll: true });
    }
    if (target.dataset.restoreCompanion) {
      const id = target.dataset.restoreCompanion;
      const { relatedEdges } = this.relatedContext();
      if (!m.includeRelated && target.checked) {
        m.includeRelated = true;
        m.excludedRelated = relatedEdges.map((edge) => edge.to).filter((other) => key(other) !== key(id));
      } else if (target.checked) {
        m.excludedRelated = (m.excludedRelated || []).filter((item) => key(item) !== key(id));
      } else {
        m.excludedRelated = [...new Set([...(m.excludedRelated || []), id])];
      }
      this.syncCloneConstraints();
      this.invalidate(); this.render();
      [...this.root.querySelectorAll("[data-restore-companion]")].find((input) => input.dataset.restoreCompanion === id)?.focus({ preventScroll: true });
    }
    if (target.dataset.shareableMode) {
      const id = target.dataset.shareableMode;
      m.includeRelated = true;
      m.excludedRelated = target.value === "share"
        ? [...new Set([...(m.excludedRelated || []), id])]
        : (m.excludedRelated || []).filter((item) => key(item) !== key(id));
      this.invalidate(); this.render();
      [...this.root.querySelectorAll("[data-shareable-mode]")].find((sel) => sel.dataset.shareableMode === id)?.focus({ preventScroll: true });
    }
    if (target.id === "bundle-immutable") { m.immutableConflict = target.value; this.invalidate(); this.render(); this.root.querySelector("#bundle-immutable")?.focus(); }
    if (target.id === "bundle-pool-mode") { m.backendPoolMode = target.value; this.invalidate(); this.render(); this.root.querySelector("#bundle-pool-mode")?.focus(); }
    if (target.name === "bundle-mode") {
      const wasClone = m.mode === "clone";
      m.mode = target.value;
      if (wasClone !== (m.mode === "clone")) this.resetContextInputs();
      if (m.mode === "clone") m.includeRelated = true;
      this.syncCloneConstraints();
      this.invalidate(); this.render();
      this.root.querySelector(`[name="bundle-mode"][value="${m.mode}"]`)?.focus();
    }
    if (target.id === "bundle-target-sub") {
      m.referenceBindings = {};
      m.customBindingModes = {};
      this.setTarget(target.value, "");
      this.render(); this.root.querySelector("#bundle-target-sub")?.focus();
    }
    if (target.id === "bundle-target-group") {
      this.setTarget(this.targetSubscriptionId(), target.value);
      this.render(); this.root.querySelector("#bundle-target-group")?.focus();
    }
    if (target.id === "bundle-target-location") {
      m.targetLocation = target.value;
      m.referenceBindings = {};
      this.syncCloneConstraints();
      this.invalidate(); this.render();
      this.root.querySelector("#bundle-target-location")?.focus();
    }
    if (target.dataset.smartBinding) {
      const refKey = key(target.dataset.smartBinding);
      m.referenceBindings ||= {};
      m.customBindingModes ||= {};
      if (target.value === "__custom__") {
        m.customBindingModes[refKey] = true;
        m.referenceBindings[refKey] = "";
      } else {
        delete m.customBindingModes[refKey];
        m.referenceBindings[refKey] = target.value;
      }
      this.invalidate(); this.render();
    }
    if (target.id === "bundle-approve") { m.approved = target.checked; this.updateGates(); }
  }

  openTargetModal() {
    const modal = this.modalControls();
    const t = this.targets;
    if (!modal || !t?.enabled) return;
    const { sid, subLabel, sourceRg, locationChoices, defaultLocLabel, sourceLocations } = this.targetContextInfo();
    openTargetLocationPicker({
      ...modal,
      state: this.state,
      subscriptions: t.subscriptions,
      currentSubscription: t.currentSubscription,
      groupsBySub: t.groups,
      loadGroups: async (subId) => {
        if (t.groups[subId]) return t.groups[subId];
        const data = await this.api.restoreTargets(subId);
        const rSid = data.subscriptionId || subId;
        t.groups[rSid] = Array.isArray(data.resourceGroups) ? data.resourceGroups : [];
        return t.groups[rSid];
      },
      selectedSubscription: sid,
      selectedGroup: this.model.targetGroup || "",
      keepSameOption: {
        subscriptionId: t.currentSubscription,
        subscriptionName: t.subscriptions.find((s) => key(s.subscriptionId) === key(t.currentSubscription))?.name || subLabel,
        resourceGroup: sourceRg,
        location: sourceLocations[0] || "",
        label: "원본과 같은 리소스 그룹 유지",
        hint: "접두사·접미사·일련 번호·직접 지정으로 원본 리소스와 다른 이름으로 생성합니다",
      },
      locations: locationChoices,
      selectedLocation: this.model.targetLocation || "",
      defaultLocationLabel: defaultLocLabel,
      returnFocusSelector: '[data-bundle="pick-target"]',
      helpers: { esc, icon },
      onSelect: ({ subscriptionId, resourceGroup, location }) => {
        const prevSub = this.targetSubscriptionId();
        const prevLoc = this.model.targetLocation || "";
        this.model.targetLocation = location || "";
        if (key(subscriptionId || prevSub) !== key(prevSub) || key(this.model.targetLocation) !== key(prevLoc)) {
          this.model.referenceBindings = {};
          this.model.customBindingModes = {};
        }
        this.setTarget(subscriptionId || t.currentSubscription, resourceGroup || "");
        this.render();
      },
    });
  }

  async openBindingModal(refId, mode, idx) {
    const modal = this.modalControls();
    if (!modal) return;
    const t = this.targets;
    const { sid, subLabel, effectiveRegion } = this.targetContextInfo();
    if (t?.enabled && sid && !t.networks?.[sid] && typeof this.api?.restoreTargets === "function") {
      t.networks ||= {};
      try {
        const data = await this.api.restoreTargets(sid, { networks: true });
        const rSid = data.subscriptionId || sid;
        t.networks[rSid] = Array.isArray(data.virtualNetworks) ? data.virtualNetworks : [];
      } catch {
        t.networks[sid] = [];
      }
    }
    const vnets = t?.networks?.[sid] || [];
    const refLow = key(refId);
    openNetworkBindingPicker({
      ...modal,
      mode,
      vnets,
      subscriptionLabel: subLabel,
      selectedId: this.model.referenceBindings?.[refLow] || "",
      sourceRefId: refId,
      sourceLabel: shortNetworkPath(refId),
      allowKeepSource: !this.isCrossBoundary(),
      preferredLocation: effectiveRegion,
      returnFocusSelector: `[data-binding-idx="${idx}"]`,
      helpers: { esc, icon },
      onSelect: (chosenId) => {
        this.model.referenceBindings ||= {};
        this.model.customBindingModes ||= {};
        delete this.model.customBindingModes[refLow];
        this.model.referenceBindings[refLow] = chosenId || "";
        this.invalidate();
        this.render();
      },
    });
  }

  async openAgentMemoryModal() {
    const modal = this.modalControls();
    if (!modal) return;
    modal.openDialog(
      "Foundry 에이전트 · 자가 진화 메모리",
      `<div class="operation-strip" role="status"><span class="spinner"></span>Blob 저장소의 에이전트 진화 메모리를 조회하고 있습니다.</div>`,
      `<button class="button" type="button" id="agent-memory-close">닫기</button>`,
    );
    const bindClose = () => {
      modal.dialogElement?.querySelector?.("#agent-memory-close")?.addEventListener("click", () => modal.closeDialog(), { once: true });
    };
    bindClose();
    try {
      const status = typeof this.api?.agentStatus === "function"
        ? await this.api.agentStatus()
        : {
            foundryConfigured: Boolean(this.state?.workspace?.foundryAgent?.configured),
            engineMode: this.state?.workspace?.foundryAgent?.engineMode || "adaptive-local",
            agentName: this.state?.workspace?.foundryAgent?.agentName || "armbackup-restore-agent",
            modelDeployment: this.state?.workspace?.foundryAgent?.modelDeployment || "",
            memoryCount: (this.model.plan?.agentPlan?.recalledMemories || []).length,
            learnedApiVersionCount: 0,
            learnedFieldRuleCount: 0,
            learnedApiVersions: {},
            recentMemories: this.model.plan?.agentPlan?.recalledMemories || [],
          };
      modal.openDialog(
        "Foundry 에이전트 · 자가 진화 메모리",
        renderAgentMemoryDialogBody(status, { esc, icon, formatTime: (val) => this.time(val) }),
        `<button class="button" type="button" id="agent-memory-close">닫기</button>`,
      );
      bindClose();
    } catch (error) {
      modal.openDialog(
        "Foundry 에이전트 · 자가 진화 메모리",
        `<div class="diff-empty-state unconfirmed">${esc(error instanceof Error ? error.message : "에이전트 상태를 불러오지 못했습니다.")}</div>`,
        `<button class="button" type="button" id="agent-memory-close">닫기</button>`,
      );
      bindClose();
    }
  }

  openExtraResourcesModal() {
    const modal = this.modalControls();
    if (!modal || !this.graph?.nodes) return;
    const m = this.model;
    const { primaryIds, primaryKeys, candidateNodes, extraSelectedNodes } = this.extraBundleContext();
    const items = candidateNodes.map((node) => {
      const stateRes = (this.state?.resources || []).find((r) => key(r.id) === key(node.id));
      return {
        node,
        resource: stateRes || {
          id: node.id,
          name: node.name,
          type: node.resourceType || "",
          typeLabel: node.label || node.resourceType || "",
          groupId: String(node.id || "").split("/").slice(0, 5).join("/"),
          tags: node.tags || {},
        },
      };
    });
    const { chosen } = this.relatedContext();
    const chosenSet = new Set(chosen.map((n) => key(n.id)));
    const directSet = new Set((m.selected || []).map(key));
    openResourcePicker({
      ...modal,
      state: this.state || { scopes: [] },
      items,
      multiple: true,
      allowEmpty: true,
      selectedIds: extraSelectedNodes.map((node) => node.id),
      title: "함께 실행할 다른 백업 리소스 선택",
      emptyMessage: "현재 백업 시점에 함께 묶을 수 있는 다른 리소스가 없습니다.",
      disabledInfo: (entry) => {
        const node = entry.node;
        const implied = chosenSet.has(key(node.id)) && !directSet.has(key(node.id));
        if (!node.restoreSupported) return { disabled: true, checked: false, badge: "지원 제외", reason: node.blockedReason || "복원을 지원하지 않는 리소스입니다" };
        if (implied) return { disabled: true, checked: true, badge: "연관 자동 포함", reason: "선택한 리소스의 연관 리소스로 자동 포함됩니다" };
        return null;
      },
      returnFocusSelector: '[data-bundle="pick-extra-resources"]',
      helpers: { esc, icon },
      onSelect: (nextExtraIds) => {
        const cleanExtras = (nextExtraIds || []).filter((id) => !primaryKeys.has(key(id)));
        m.selected = [...primaryIds, ...cleanExtras];
        this.syncCloneConstraints();
        this.invalidate();
        this.render();
      },
    });
  }

  async click(event) {
    const stepToggle = event.target.closest?.("[data-restore-step-toggle]");
    if (stepToggle?.dataset?.restoreStepToggle && !stepToggle.disabled) {
      const stepNum = Number(stepToggle.dataset.restoreStepToggle);
      if (stepNum === 3) {
        event.stopPropagation?.();
        this.model.stepOverrides ||= {};
        const currentOpen = this.isStep3Expanded();
        this.model.stepOverrides[3] = !currentOpen;
        this.render();
        this.root.querySelector?.('[data-restore-step-toggle="3"]')?.focus?.({ preventScroll: true });
        if (!currentOpen) {
          scrollRestoreSectionIntoView(this.root.querySelector?.("#restore-step-3") || this.root);
        }
        return;
      }
    }
    const nameModeBtn = event.target.closest?.("[data-clone-name-mode]");
    if (nameModeBtn?.dataset?.cloneNameMode && !nameModeBtn.disabled && !this.model.busy) {
      const nextMode = nameModeBtn.dataset.cloneNameMode;
      if (CLONE_NAME_MODES.includes(nextMode) && this.model.cloneNameMode !== nextMode) {
        const m = this.model;
        const { topChosen } = this.relatedContext();
        const directIds = new Set((m.selected || []).map(key));
        const primaryNode = topChosen.find((n) => directIds.has(key(n.id))) || topChosen[0] || null;
        for (const node of topChosen) {
          if (!node.cloneHints?.dnsLabel) continue;
          const dKey = key(node.id);
          const prevAutoDns = suggestCloneDnsLabel(node.cloneHints.dnsLabel, m, resolveCloneTargetName(node, m), node.name);
          if (m.smartDnsLabels?.[dKey] === prevAutoDns || this.autoPrefilledDns?.has(dKey)) {
            delete m.smartDnsLabels[dKey];
            this.autoPrefilledDns?.delete(dKey);
          }
        }
        if (nextMode === "direct") {
          m.directNames ||= {};
          this.autoPrefilledDirectNames ||= new Map();
          for (const node of topChosen) {
            const nKey = key(node.id);
            if (!m.directNames[nKey]) {
              const prevResolved = resolveCloneTargetName(node, m);
              const fallback = prevResolved && (m.targetGroup || key(prevResolved) !== key(node.name))
                ? prevResolved
                : `${node.name}-copy`.slice(0, 80);
              m.directNames[nKey] = fallback;
              if (!directIds.has(nKey)) this.autoPrefilledDirectNames.set(nKey, fallback);
            }
          }
        } else if (nextMode === "sequence" && !m.cloneSequence) {
          m.cloneSequence = nextSequenceToken(primaryNode?.name || "");
        } else if (nextMode === "suffix" && !m.cloneSuffix && !m.targetGroup) {
          m.cloneSuffix = "copy";
        }
        m.cloneNameMode = nextMode;
        this.invalidate();
        this.render();
      }
      this.root.querySelector?.(`[data-clone-name-mode="${nextMode}"]`)?.focus({ preventScroll: true });
      return;
    }
    const seqStepBtn = event.target.closest?.("[data-seq-step]");
    if (seqStepBtn?.dataset?.seqStep && !seqStepBtn.disabled && !this.model.busy) {
      const delta = Number(seqStepBtn.dataset.seqStep) || 0;
      const hadPlan = Boolean(this.model.plan);
      this.model.cloneSequence = stepSequenceToken(this.model.cloneSequence, delta);
      const seqInput = this.root.querySelector?.("#bundle-sequence");
      if (seqInput) seqInput.value = this.model.cloneSequence;
      this.invalidate();
      this.syncPlanPaneAfterInput(hadPlan);
      this.refreshClonePreviewChips();
      this.updateGates();
      seqStepBtn.focus?.({ preventScroll: true });
      return;
    }
    const shareChoice = event.target.closest?.("[data-shareable-choice]");
    if (shareChoice?.dataset?.shareableChoice && !shareChoice.disabled && !this.model.busy) {
      const id = shareChoice.dataset.shareableId;
      const val = shareChoice.dataset.shareableChoice;
      if (this.model.cloneScenarioId && this.model.cloneScenarioId !== "custom") this.model.cloneScenarioId = "current-options";
      this.model.includeRelated = true;
      this.model.excludedRelated = val === "share"
        ? [...new Set([...(this.model.excludedRelated || []), id])]
        : (this.model.excludedRelated || []).filter((item) => key(item) !== key(id));
      this.invalidate();
      this.render();
      [...(this.root.querySelectorAll?.("[data-shareable-choice]") || [])].find((b) => b.dataset.shareableId === id && b.dataset.shareableChoice === val)?.focus({ preventScroll: true });
      return;
    }
    const poolChoice = event.target.closest?.("[data-pool-choice]");
    if (poolChoice?.dataset?.poolChoice && !poolChoice.disabled && !this.model.busy) {
      const val = poolChoice.dataset.poolChoice;
      if (this.model.cloneScenarioId && this.model.cloneScenarioId !== "custom") this.model.cloneScenarioId = "current-options";
      this.model.backendPoolMode = val;
      this.invalidate();
      this.render();
      this.root.querySelector?.(`[data-pool-choice="${val}"]`)?.focus({ preventScroll: true });
      return;
    }
    const immChoice = event.target.closest?.("[data-immutable-choice]");
    if (immChoice?.dataset?.immutableChoice && !immChoice.disabled && !this.model.busy) {
      const val = immChoice.dataset.immutableChoice;
      this.model.immutableConflict = val;
      this.invalidate();
      this.render();
      this.root.querySelector?.(`[data-immutable-choice="${val}"]`)?.focus({ preventScroll: true });
      return;
    }
    const bindingBtn = event.target.closest?.("[data-bundle-pick-binding]");
    if (bindingBtn?.dataset?.bundlePickBinding && !bindingBtn.disabled && !this.model.busy) {
      await this.openBindingModal(bindingBtn.dataset.bundlePickBinding, bindingBtn.dataset.bindingMode || "subnet", bindingBtn.dataset.bindingIdx || "0");
      return;
    }
    const sampleOverride = event.target.closest?.("[data-sample-override]");
    if (sampleOverride?.dataset?.sampleOverride && !sampleOverride.disabled && !this.model.busy) {
      const line = sampleOverride.dataset.sampleOverride;
      const existing = String(this.model.overridesText || "").trim();
      const lines = existing ? existing.split(/\r?\n/) : [];
      if (!lines.includes(line)) lines.push(line);
      this.model.overridesText = lines.join("\n");
      this.invalidate();
      this.render();
      this.root.querySelector?.("#bundle-overrides")?.focus({ preventScroll: true });
      return;
    }
    const sampleBtn = event.target.closest?.("[data-sample-field]");
    if (sampleBtn?.dataset?.sampleField && !sampleBtn.disabled && !this.model.busy) {
      const field = sampleBtn.dataset.sampleField;
      const k = sampleBtn.dataset.sampleKey;
      const val = sampleBtn.dataset.sampleValue || "";
      if (field && k) {
        this.model[field] ||= {};
        this.model[field][k] = val;
        if (field === "smartPrivateIps") this.autoPrefilledIps?.delete(k);
        if (field === "smartDnsLabels") this.autoPrefilledDns?.delete(k);
        if (field === "referenceBindings") {
          this.model.customBindingModes ||= {};
          delete this.model.customBindingModes[k];
        }
        this.invalidate();
        this.render();
      }
      return;
    }
    if (!this.model.busy && !event.target.closest("input, button, a, label, select, textarea")) {
      const row = event.target.closest("[data-bundle-row]");
      if (row) {
        const id = row.dataset.bundleRow;
        const m = this.model;
        const has = m.selected.some((item) => key(item) === key(id));
        m.selected = has ? m.selected.filter((item) => key(item) !== key(id)) : [...m.selected, id];
        this.invalidate();
        this.render();
        [...this.root.querySelectorAll("[data-bundle-select]")].find((input) => input.dataset.bundleSelect === id)?.focus({ preventScroll: true });
        return;
      }
    }
    const target = event.target.closest("[data-bundle]");
    if (!target || target.disabled || this.model.busy) return;
    const action = target.dataset.bundle;
    if (action === "pick-target") { this.openTargetModal(); return; }
    if (action === "pick-extra-resources") { this.openExtraResourcesModal(); return; }
    if (action === "clear-extra-resources") {
      const { primaryIds } = this.extraBundleContext();
      this.model.selected = [...primaryIds];
      this.syncCloneConstraints();
      this.invalidate();
      this.render();
      this.root?.querySelector?.('[data-bundle="pick-extra-resources"]')?.focus?.({ preventScroll: true });
      return;
    }
    if (action === "agent-memory") { await this.openAgentMemoryModal(); return; }
    if (action === "replan-from-failure") {
      const fail = this.model.failedExecution;
      if (fail && typeof fail === "object") {
        this.model.failureContext = {
          ...(fail.failedJobId ? { failedJobId: fail.failedJobId } : {}),
          ...(fail.errorCode ? { errorCode: fail.errorCode } : {}),
          ...(fail.errorMessage ? { errorMessage: fail.errorMessage } : {}),
          ...(fail.liveSummary ? { liveSummary: fail.liveSummary } : {}),
          ...(fail.operatorGuidance ? { operatorGuidance: fail.operatorGuidance } : {}),
          ...(fail.suggestedClonePrefix ? { suggestedClonePrefix: fail.suggestedClonePrefix } : {}),
        };
        if (this.model.mode === "clone" && fail.suggestedClonePrefix && this.model.cloneNameMode === "prefix") {
          this.model.clonePrefix = fail.suggestedClonePrefix;
        }
      }
      this.model.failedExecution = null;
      this.model.error = "";
      this.autoReviewDoneForKey = "";
      this.forceNextReplan = true;
      this.invalidate();
      await this.load();
      return;
    }
    if (action === "reload") { this.model.error = ""; this.invalidate(); await this.load(); return; }
    if (action === "retarget") { if (this.targets) this.targets.error = ""; this.render(); return; }
    if (action === "clear") { this.model.selected = []; this.invalidate(); this.render(); return; }
    if (action === "logs") { this.onLogs(this.model.result?.ticket || this.model.result?.runId || ""); return; }
    const m = this.model;
    if (action === "execute" && this.executeBlocked()) throw new Error(this.executeBlockedReason() || "실행 전 확인 조건을 점검하세요.");
    this.mutating = ["backup", "execute"].includes(action);
    m.busy = true; m.error = ""; this.render();
    let scrollTargetStep = 0;
    try {
      if (action === "review") {
        const { subnetLookup } = this.networkLookup();
        const plan = await this.api.bundleReview(bundleReviewInput(m, this.graph, subnetLookup));
        if (this.alive) {
          m.plan = plan;
          if (typeof plan.includeRelated === "boolean") m.includeRelated = plan.includeRelated;
          if (plan?.agentPlan) this.applyAgentAnalysis(plan.agentPlan);
          this.planStale = false;
          if (m.stepOverrides) delete m.stepOverrides;
          scrollTargetStep = 3;
          const skipped = nonRestorableItems(plan);
          if (skipped.length) {
            const sample = skipped.slice(0, 3).map((item) => `• ${item.name} · ${item.path}: ${item.reason}`).join("\n");
            const more = skipped.length > 3 ? `\n외 ${skipped.length - 3}건은 계획의 ‘복원·복제 시 달라지는 값’에서 확인하세요.` : "";
            const title = m.mode === "clone"
              ? `복제 계획 확인 · 자동 보정(임시 샘플 값) 또는 제외 항목 ${skipped.length}건을 반영해 복제를 준비했습니다.`
              : `복원할 수 없거나 현재 값을 유지·보정하는 속성이 ${skipped.length}건 있습니다. 가능한 속성을 모두 적용합니다.`;
            this.notify?.({
              key: "bundle-partial",
              level: "warning",
              message: `${title}\n${sample}${more}`,
            });
          }
        }
      }
      if (action === "diagnose") {
        this.diagnostics = { loading: true }; this.render();
        const data = await this.api.diagnostics(target.dataset.id);
        if (this.alive) this.diagnostics = data;
      }
      if (["backup", "execute"].includes(action)) {
        const payload = action === "backup"
          ? { resourceIds: m.selected, includeRelated: m.includeRelated,
              ...(m.includeRelated && m.excludedRelated.length ? { excludedRelated: m.excludedRelated } : {}) }
          : { planId: m.plan.id, approvalSha256: m.plan.approvalSha256,
              confirmGroup: m.mode === "clone" ? "" : (m.confirmGroup || this.confirmValue()) };
        const actionName = action === "backup" ? "bundle-backup" : "bundle-restore";
        if (typeof this.startBackground === "function") {
          const submittedJob = await this.startBackground(actionName, payload, { mode: m.mode });
          this.activeJob = submittedJob;
          m.result = null;
          this.invalidate();
          this.mutating = false;
          m.busy = false;
          if (this.alive) {
            this.render();
            if (this.embedded) {
              scrollRestoreSectionIntoView(this.root?.querySelector?.("#restore-step-3") || this.root);
            }
          }
          return;
        }
        const job = await this.run(actionName, payload);
        m.result = job.result; this.invalidate(); this.planStale = false; m.busy = false;
        scrollTargetStep = 3;
        if (action === "backup") m.runId = job.result.runId;
        else {
          const portalPrimary = portalTargetLinks(job.result, job.result?.tenantId || this.state?.workspace?.tenantId || "")[0] || null;
          const notifyActions = portalPrimary
            ? [{ label: `Azure 포털에서 열기 · ${portalPrimary.name}`, href: portalPrimary.url, external: true }]
            : [];
          if (Array.isArray(job.result?.omittedOrKept) && job.result.omittedOrKept.length) {
            const items = job.result.omittedOrKept;
            const sample = items.slice(0, 3).map((item) => `• ${item.resource} · ${item.path}`).join("\n");
            const doneTitle = m.mode === "clone"
              ? `복제 완료 · 자동 보정(임시 샘플 값) 또는 제외 항목 ${items.length}건이 함께 반영되었습니다.`
              : `가능한 설정 복원 완료 · 복원 불가/불변 속성 ${items.length}건은 제외 또는 현재 값으로 유지했습니다.`;
            this.notify?.({
              key: "bundle-partial-done",
              level: "warning",
              message: `${doneTitle}\n${sample}`,
              actions: notifyActions,
            });
          } else if (portalPrimary) {
            this.notify?.({
              key: "bundle-done",
              level: "success",
              message: m.mode === "clone"
                ? `${portalPrimary.name} 복제를 완료하고 사후 형상 일치를 확인했습니다.`
                : `${portalPrimary.name} 복원을 완료하고 안전 백업·사후 형상 일치를 확인했습니다.`,
              actions: notifyActions,
            });
          }
        }
        if (this.alive) {
          this.root.querySelector(".bundle-result")?.remove();
          this.root.insertAdjacentHTML(this.embedded ? "afterbegin" : "beforeend", this.resultView());
        }
        await this.refresh();
      }
    } catch (error) {
      if (action === "execute") this.invalidate();
      if (action === "diagnose") this.diagnostics = { error: error.message };
      throw error;
    } finally {
      m.busy = false;
      if (this.alive) {
        this.render();
        if (this.embedded && scrollTargetStep) {
          scrollRestoreSectionIntoView(this.root?.querySelector?.(`#restore-step-${scrollTargetStep}`) || this.root);
        }
      }
    }
  }
}
