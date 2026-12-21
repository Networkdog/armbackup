import catalog from "./resource-support.json" with { type: "json" };
import { helpTipHtml } from "./action-tooltip.mjs";

export const SUPPORTED_RESOURCES = catalog.resources;
export const COMPANION_RESOURCES = catalog.companions || [];
export const ROADMAP_RESOURCES = catalog.roadmap || [];
export const RELATION_LABELS = {
  contained: "부모 내부 포함",
  exclusive: "1:1 전용 (RG 노출)",
  shareable: "공유 가능 (RG 노출)",
  "shared-infra": "기반 인프라 · 조회 검증",
  excluded: "복제·복원 제외",
};
export const officialPolicyTypes = (types) => types.map((type) => type.toLowerCase())
  .filter((type) => SUPPORTED_RESOURCES.some((entry) => entry.type === type));
export const legacyPolicyTypes = (types) => types.filter((type) =>
  !SUPPORTED_RESOURCES.some((entry) => entry.type === type.toLowerCase()));

const companionLabel = (type) =>
  COMPANION_RESOURCES.find((item) => item.type.toLowerCase() === type.toLowerCase())?.label || type;

export function resourceBackupCompanions(entry) {
  const related = (entry.relatedTypes || []).map(companionLabel);
  const contained = (entry.containedTypes || []).map(companionLabel);
  const inline = entry.inlineComponents || [];
  return {
    relatedText: related.length ? related.join(" · ") : "없음",
    dependentText: [...contained, ...inline].join(" · ") || "없음",
  };
}

export function resourceTypeOptionHtml(entry, checked, { esc, icon }, count = null) {
  const { relatedText, dependentText } = resourceBackupCompanions(entry);
  const description = `${entry.scope}\n연관 리소스: ${relatedText}\n종속 리소스: ${dependentText}\n${entry.excluded}`;
  return `<div class="type-option ${checked ? "checked" : ""}"><label class="type-option-select"><input type="checkbox" data-type="${esc(entry.type)}" ${checked ? "checked" : ""}>${icon(entry.icon)}<strong>${esc(entry.label)}</strong>${count === null ? "" : `<span class="type-option-count">${esc(count)}</span>`}</label>${helpTipHtml(entry.label, description)}</div>`;
}

export function relatedPolicyResources(resources, current, roots) {
  const selected = new Set(roots.map((resource) => resource.id.toLowerCase()));
  const byId = new Map(resources.map((resource) => [resource.id.toLowerCase(), resource]));
  function references(value) {
    if (Array.isArray(value)) return value.flatMap(references);
    if (!value || typeof value !== "object") return [];
    return Object.entries(value).flatMap(([name, child]) =>
      name.toLowerCase() === "id" && typeof child === "string" ? [child.toLowerCase()] : references(child));
  }
  for (const root of roots) {
    const profile = SUPPORTED_RESOURCES.find((entry) => entry.type === root.type.toLowerCase());
    if (!profile) continue;
    for (const identifier of references(current[root.id.toLowerCase()]?.raw)) {
      const related = byId.get(identifier);
      if (related && profile.relatedTypes.includes(related.type.toLowerCase())) selected.add(identifier);
    }
    for (const resource of resources) {
      if (resource.id.toLowerCase().startsWith(root.id.toLowerCase() + "/")
          && profile.containedTypes.includes(resource.type.toLowerCase())) selected.add(resource.id.toLowerCase());
    }
  }
  return resources.filter((resource) => selected.has(resource.id.toLowerCase()));
}
