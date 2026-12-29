import assert from "node:assert/strict";
import test from "node:test";
import {
  BundlePanel,
  applySequenceName,
  azurePortalResourceUrl,
  bundleSelection,
  bundleReviewInput,
  cloneScenarioInput,
  nextSequenceToken,
  portalTargetLinks,
  resolveCloneTargetName,
  stepSequenceToken,
  suggestCloneDnsLabel,
} from "../src/armbackup/ui_static/bundle-panel.mjs";
import { LiveClient, readableJob } from "../src/armbackup/ui_static/live-client.mjs";

const graph = {
  nodes: [{ id: "/profile", restoreSupported: true }, { id: "/profile/endpoint", parentId: "/profile", restoreSupported: true },
    { id: "/ip", restoreSupported: true }, { id: "/blocked", restoreSupported: false }],
  edges: [{ from: "/profile/endpoint", to: "/ip", kind: "reference" },
    { from: "/profile", to: "/external", kind: "shared" }],
  addresses: [{ from: "/profile/endpoint", address: "10.1.0.4", automaticRestore: false }],
};
const model = () => ({ runId: "run1", selected: ["/profile"], includeRelated: false,
  mode: "update", ticket: " INC-1 ", reason: " approved repair ", ack: true });

test("single selection includes contained children but not related or shared roots", () => {
  assert.deepEqual(bundleSelection(graph, ["/PROFILE"], false).map((node) => node.id), ["/profile", "/profile/endpoint"]);
  assert.deepEqual(bundleSelection(graph, ["/profile"], true).map((node) => node.id), ["/profile", "/profile/endpoint", "/ip"]);
  assert.equal(graph.nodes.length, 4);
});

test("review requires a same-run backup, supported profiles and defaults optional audit fields", () => {
  const input = bundleReviewInput(model(), graph);
  assert.equal(input.ticket, "INC-1"); assert.equal(input.reason, "approved repair");
  assert.deepEqual(input.resourceIds, ["/profile"]); assert.equal(input.acknowledgeExternal, true);
  const blankAudit = bundleReviewInput({ ...model(), ticket: "", reason: "" }, graph);
  assert.equal(blankAudit.ticket, "RESTORE");
  assert.match(blankAudit.reason, /복원/);
  for (const changes of [{ runId: "current" }, { selected: [] }, { selected: ["/blocked"] },
    { ticket: "ab" }, { reason: "x" }, { ack: false }, { mode: "upsert" }]) {
    assert.throws(() => bundleReviewInput({ ...model(), ...changes }, graph));
  }
});

test("expanded child resources count toward the 50-resource limit", () => {
  const many = { nodes: [graph.nodes[0], ...Array.from({ length: 50 }, (_, i) => ({
    id: `/profile/child${i}`, parentId: "/profile", restoreSupported: true,
  }))], edges: [], addresses: [] };
  assert.throws(() => bundleReviewInput(model(), many), /1~50/);
});

test("clone is explicit and requires a validated target prefix", () => {
  const input = bundleReviewInput({ ...model(), mode: "clone", clonePrefix: "twin" }, graph);
  assert.equal(input.mode, "clone"); assert.equal(input.clonePrefix, "twin");
  assert.throws(() => bundleReviewInput({ ...model(), mode: "clone", clonePrefix: "../outside" }, graph), /접두사/);
  assert.equal(bundleReviewInput(model(), graph).clonePrefix, undefined);
});

test("clone scenario input is explicit, clone-only, and validates custom prompt and spoke CIDR presence", () => {
  assert.equal(cloneScenarioInput(model()), null);
  assert.equal(cloneScenarioInput({ ...model(), cloneScenarioId: "custom", cloneScenarioPrompt: "ignored" }), null);
  const clone = { ...model(), mode: "clone", clonePrefix: "copy", cloneScenarioId: "custom",
    cloneScenarioPrompt: "  개발용으로 복제하고 원본 네트워크를 변경하지 마.  ",
    cloneScenarioCatalogs: [{ scenarios: [{ id: "operator-spoke", effects: { readdressVnet: true } }] }] };
  assert.deepEqual(bundleReviewInput(clone, graph).cloneScenario, {
    id: "custom", prompt: "개발용으로 복제하고 원본 네트워크를 변경하지 마.",
  });
  assert.throws(() => cloneScenarioInput({ ...clone, cloneScenarioPrompt: "short" }), /10~4000/);
  assert.throws(() => cloneScenarioInput({ ...clone, cloneScenarioId: "operator-spoke" }), /CIDR/);
  assert.deepEqual(cloneScenarioInput({ ...clone, cloneScenarioId: "operator-spoke",
    cloneScenarioInputs: { addressPrefix: "10.80.0.0/16" } }), {
    id: "operator-spoke", inputs: { addressPrefix: "10.80.0.0/16" },
  });
});

test("scenario choices render as native radio rows with explicit manual peering and custom prompt", () => {
  const panel = Object.create(BundlePanel.prototype);
  panel.model = { mode: "clone", cloneScenarioId: "vnet-spoke", cloneScenarioInputs: { addressPrefix: "10.80.0.0/16" },
    cloneScenarioCatalogs: [{ observedRole: "spoke-candidate", scenarios: [
      { id: "vnet-spoke", title: "Spoke 구성 복제", description: "Hub 연결은 후속 설정",
        effects: { readdressVnet: true }, portalTodos: ["양측 피어링을 직접 설정하세요."] },
    ] }] };
  const html = panel.cloneScenarioSectionHtml("");
  assert.match(html, /<fieldset/);
  assert.match(html, /type="radio" name="clone-scenario"/);
  assert.match(html, /새 VNet 주소 대역/);
  assert.match(html, /자동 실행하지 않는 후속 작업/);
  assert.match(html, /양측 피어링/);
  panel.model.cloneScenarioId = "custom";
  panel.model.cloneScenarioPrompt = "<unsafe>";
  assert.match(panel.cloneScenarioSectionHtml(""), /&lt;unsafe&gt;/);
  assert.match(panel.cloneScenarioSectionHtml(""), /입력 중에는 에이전트를 호출하지 않습니다/);
});

test("changing a scenario invalidates approval and applies its actual scope defaults", async () => {
  const panel = Object.create(BundlePanel.prototype);
  panel.model = { mode: "clone", plan: { id: "old" }, approved: true, includeRelated: true,
    excludedRelated: ["/ip"], cloneScenarioCatalogs: [{ scenarios: [
      { id: "configuration-only", effects: { includeRelated: false, backendPoolMode: "empty" } },
    ] }] };
  panel.root = { querySelector: () => null };
  panel.isJobRunning = () => false;
  panel.syncCloneConstraints = () => {};
  panel.render = () => {};
  await panel.change({ target: { name: "clone-scenario", value: "configuration-only", dataset: {} } });
  assert.equal(panel.model.plan, null);
  assert.equal(panel.model.approved, false);
  assert.equal(panel.model.includeRelated, false);
  assert.equal(panel.model.backendPoolMode, "empty");
  assert.deepEqual(panel.model.excludedRelated, []);
});

test("typing a custom prompt invalidates the plan but never automatically invokes the agent", () => {
  const panel = Object.create(BundlePanel.prototype);
  panel.model = { ...model(), mode: "clone", plan: { id: "old" }, cloneScenarioId: "custom" };
  panel.syncPlanPaneAfterInput = () => {};
  panel.updateGates = () => {};
  panel.input({ target: { id: "clone-scenario-prompt", value: "개발용 복제 조건을 입력합니다.", dataset: {} } });
  assert.equal(panel.model.plan, null);
  assert.equal(panel.model.cloneScenarioPrompt, "개발용 복제 조건을 입력합니다.");
  panel.embedded = true;
  panel.alive = true;
  panel.graph = graph;
  panel.isJobRunning = () => false;
  panel.api = { bundleReview: () => assert.fail("Agent must not run while typing") };
  panel.maybeAutoReview();
});

test("clone can target another subscription and resource group, where the name prefix is optional", () => {
  const target = { mode: "clone", clonePrefix: "", targetSubscription: "sub-2", targetGroup: "rg-dr" };
  const input = bundleReviewInput({ ...model(), ...target }, graph);
  assert.equal(input.targetSubscriptionId, "sub-2"); assert.equal(input.targetResourceGroup, "rg-dr");
  assert.equal(input.clonePrefix, undefined);
  assert.equal(bundleReviewInput({ ...model(), ...target, clonePrefix: "dr" }, graph).clonePrefix, "dr");
  assert.throws(() => bundleReviewInput({ ...model(), ...target, clonePrefix: "BAD" }, graph), /접두사/);
  assert.throws(() => bundleReviewInput({ ...model(), ...target, targetGroup: "" }, graph), /대상 리소스 그룹/);
  assert.throws(() => bundleReviewInput({ ...model(), mode: "clone", clonePrefix: "" }, graph), /접두사가 필요/);
  const update = bundleReviewInput({ ...model(), mode: "update", targetSubscription: "sub-2", targetGroup: "rg-dr" }, graph);
  assert.equal(update.targetResourceGroup, undefined);
});

test("clone form offers subscriptions and resource groups and asks for no confirmation", () => {
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    model: { ...model(), mode: "clone", clonePrefix: "", targetSubscription: "sub-2", targetGroup: "rg-dr",
      plan: { id: "p", approvalSha256: "sha", actions: [], confirmation: "rg-dr",
        target: { subscriptionName: "복구 구독", resourceGroup: "rg-dr" } }, approved: false, confirmGroup: "", busy: false },
    state: { workspace: { inventoryScope: "subscription", scopeConfirmation: "sub-1", resourceGroup: "storage-rg" } },
    targets: { loading: false, loaded: true, error: "", enabled: true, currentSubscription: "sub-1",
      subscriptions: [{ subscriptionId: "sub-1", name: "운영" }, { subscriptionId: "sub-2", name: "복구 구독" }],
      groups: { "sub-2": [{ name: "rg-dr", location: "koreasouth" }, { name: "rg-other" }] } },
  });
  const form = panel.reviewForm("");
  assert.match(form, /data-bundle="pick-target"/);
  assert.doesNotMatch(form, /<select id="bundle-target-sub"|<select id="bundle-target-group"|<select id="bundle-target-location"/);
  assert.match(form, /복구 구독/); assert.match(form, /rg-dr/); assert.match(form, /koreasouth/);
  assert.match(form, /구독 경계를 넘는 공유 참조/); assert.match(form, /대상 위치 · 복구 구독 \/ <b>rg-dr/);
  assert.doesNotMatch(form, /최종 확인|bundle-confirm|bundle-approve/);
  assert.match(form, /복제 실행/);
  const execute = { disabled: true };
  panel.root = { querySelector: () => execute };
  panel.updateGates();
  assert.equal(execute.disabled, false);
  panel.model.plan = null;
  panel.updateGates();
  assert.equal(execute.disabled, true);
});

test("choosing a target resource group or subscription resets dependent choices and invalidates the plan", () => {
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, { model: { ...model(), mode: "clone", plan: { id: "p" }, approved: true, confirmGroup: "x",
    targetSubscription: "", targetGroup: "" }, targets: { currentSubscription: "sub-1" } });
  panel.setTarget("sub-2", "");
  assert.deepEqual([panel.model.targetSubscription, panel.model.targetGroup, panel.model.plan], ["sub-2", "", null]);
  panel.setTarget("sub-2", "rg-dr");
  assert.deepEqual([panel.model.targetSubscription, panel.model.targetGroup], ["sub-2", "rg-dr"]);
  panel.setTarget("sub-1", "rg-home");
  assert.deepEqual([panel.model.targetSubscription, panel.model.targetGroup], ["sub-1", "rg-home"]);
  panel.setTarget("sub-1", "");
  assert.deepEqual([panel.model.targetSubscription, panel.model.targetGroup], ["", ""]);
  assert.equal(panel.targetSubscriptionId(), "sub-1");
});

test("clone targets are read from fixed local routes with an encoded subscription ID", async () => {
  const calls = [];
  const client = new LiveClient(async (url) => { calls.push(url); return { ok: true, json: async () => ({}) }; });
  await client.restoreTargets(); await client.restoreTargets("a b&c");
  assert.deepEqual(calls, ["/api/restore-targets", "/api/restore-targets?subscriptionId=a%20b%26c"]);
});

test("subscription-wide restore requires one safety approval check and submits subscription confirmation automatically", async () => {
  const panel = Object.create(BundlePanel.prototype);
  const execute = { disabled: true };
  let submitted = null;
  Object.assign(panel, {
    alive: true,
    model: { ...model(), plan: { id: "approved-plan", approvalSha256: "sha", actions: [] },
      approved: false, confirmGroup: "", busy: false },
    state: { workspace: { inventoryScope: "subscription", scopeConfirmation: "subscription-uuid", resourceGroup: "storage-rg" } },
    root: { querySelector: (selector) => selector.includes("execute") ? execute : null, insertAdjacentHTML: () => {} },
    invalidate() { this.model.plan = null; this.model.approved = false; },
    render() {},
    refresh: async () => {},
    run: async (action, payload) => { submitted = { action, payload }; return { status: "Succeeded", result: { safetyRunId: "s1" } }; },
  });
  panel.updateGates();
  assert.equal(execute.disabled, true);
  await assert.rejects(panel.click({
    target: { closest: () => ({ dataset: { bundle: "execute" }, disabled: false }) },
  }), /안전 백업 보관 및 실제 리소스 복원 확인/);
  panel.model.approved = true;
  panel.updateGates();
  assert.equal(execute.disabled, false);
  const form = panel.reviewForm("");
  assert.doesNotMatch(form, /bundle-confirm|실제 LAB|같은 LAB/);
  assert.match(form, /id="bundle-approve"/);
  await panel.click({
    target: { closest: () => ({ dataset: { bundle: "execute" }, disabled: false }) },
  });
  assert.equal(submitted.payload.confirmGroup, "subscription-uuid");
});

test("bundle client calls only fixed local routes with encoded source/resource IDs", async () => {
  const calls = [];
  const client = new LiveClient(async (url, options) => {
    calls.push({ url, options }); return { ok: true, json: async () => ({ nodes: [], edges: [], addresses: [] }) };
  });
  await client.relations(); await client.bundle("run &1");
  await client.bundleReview(bundleReviewInput(model(), graph));
  await client.diagnostics("/resource?outside#");
  assert.deepEqual(calls.map((call) => call.url), ["/api/relations", "/api/bundle?runId=run%20%261",
    "/api/bundle/review", "/api/diagnostics?resourceId=%2Fresource%3Foutside%23"]);
  assert.ok(calls.every((call) => !call.options.headers.Authorization));
});

test("complex jobs label safety and full final verification rather than returning early success", () => {
  assert.match(readableJob({ action: "bundle-restore", phase: "safety-backup" }), /묶음.*안전 백업/);
  assert.match(readableJob({ action: "bundle-restore", phase: "verification" }), /사후 형상 검증/);
});

test("durable job result is visible before a slow current-state refresh finishes", async () => {
  const panel = Object.create(BundlePanel.prototype);
  let displayed = "", release;
  const waiting = new Promise((resolve) => { release = resolve; });
  let entered;
  const refreshing = new Promise((resolve) => { entered = resolve; });
  Object.assign(panel, {
    model: { ...model(), runId: "current", busy: false }, alive: true,
    render() {}, root: { querySelector: () => null, insertAdjacentHTML: (_, html) => { displayed = html; } },
    run: async () => ({ status: "Succeeded", result: { runId: "verified-new-run", capturedCount: 1 } }),
    refresh: async () => { entered(); await waiting; },
  });
  const running = panel.click({ target: { closest: () => ({ dataset: { bundle: "backup" }, disabled: false }) } });
  await refreshing;
  assert.match(displayed, /묶음 백업 완료/);
  assert.match(displayed, /verified-new-run/);
  assert.equal(panel.model.runId, "verified-new-run");
  release();
  await running;
});

test("empty gateway diagnostics omit an orphan log table header and row clicks toggle selection", async () => {
  const panel = Object.create(BundlePanel.prototype);
  let rendered = 0;
  Object.assign(panel, {
    model: { ...model(), selected: [], busy: false },
    diagnostics: { observedAt: "2026-11-12T00:00:00Z", health: { backendAddressPools: [] }, logs: { logs: [] } },
    time: () => "now",
    invalidate() {},
    render() { rendered++; },
    root: { querySelectorAll: () => [] },
  });
  const emptyView = panel.diagnosticView();
  assert.doesNotMatch(emptyView, /<table/);
  assert.match(emptyView, /수신된 진단 로그가 없습니다/);
  await panel.click({
    target: {
      closest: (selector) => selector === "[data-bundle-row]" ? { dataset: { bundleRow: "/profile" } } : null,
    },
  });
  assert.deepEqual(panel.model.selected, ["/profile"]);
  assert.equal(rendered, 1);
});

test("unified Step 03 combines branching decisions, topological plan, and step-anchored tailored options, updating live on input", async () => {
  const agwId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/applicationGateways/agw-web";
  const pipId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/publicIPAddresses/pip-web";
  const wafId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies/waf-web";
  const cloneGraph = {
    nodes: [
      { id: agwId, name: "agw-web", label: "Application Gateway", resourceType: "microsoft.network/applicationgateways", restoreSupported: true },
      { id: pipId, name: "pip-web", label: "Public IP", resourceType: "microsoft.network/publicipaddresses", restoreSupported: true, cloneHints: { dnsLabel: "contoso-web" } },
      { id: wafId, name: "waf-web", label: "WAF Policy", resourceType: "microsoft.network/applicationgatewaywebapplicationfirewallpolicies", restoreSupported: true },
    ],
    edges: [
      { from: agwId, to: pipId, kind: "reference", relation: "required", relationClass: "exclusive" },
      { from: agwId, to: wafId, kind: "reference", relation: "optional", relationClass: "shareable" },
    ],
    addresses: [],
  };
  const statusSlot = { innerHTML: "" };
  const footerZone = { innerHTML: "" };
  const adjZone = { innerHTML: "stale-adj" };
  const previewNode = { dataset: { previewFor: agwId.toLowerCase() }, textContent: "" };
  const optionNameNode = { dataset: { optionNameFor: pipId.toLowerCase() }, textContent: "" };
  const root = {
    innerHTML: "",
    querySelector(sel) {
      if (sel === "#unified-plan-status-slot") return statusSlot;
      if (sel === "#unified-footer-zone") return footerZone;
      if (sel === "#unified-adjustments-zone") return adjZone;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-preview-for]") return [previewNode];
      if (sel === "[data-option-name-for]") return [optionNameNode];
      if (sel === "[data-fqdn-preview-for]") return [];
      return [];
    },
  };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    graph: cloneGraph,
    root,
    state: { runs: [{ id: "run1", capturedAt: "2026-11-22T07:00:00Z" }], current: {}, workspace: { subscription: "s1", resourceGroup: "rg1" } },
    targets: { loading: false, loaded: true, error: "", enabled: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "운영 구독" }], groups: { s1: [{ name: "rg1", location: "koreacentral" }] } },
    model: {
      runId: "run1", selected: [agwId], includeRelated: true, excludedRelated: [],
      mode: "clone", clonePrefix: "copy", targetSubscription: "", targetGroup: "", targetLocation: "",
      smartNames: {}, smartDnsLabels: {}, smartPrivateIps: {}, smartPoolIps: {}, smartKeyVaultCerts: {},
      referenceBindings: {}, ticket: "", reason: "", overridesText: "", ack: true,
      plan: null, result: null, error: "", busy: false,
    },
  });
  panel.renderEmbedded();
  assert.match(root.innerHTML, /복제 계획 및 옵션/);
  assert.doesNotMatch(root.innerHTML, /id="restore-step-4"/);
  assert.match(root.innerHTML, /동일 리소스 그룹 · 새 이름 필수/);
  const branchIdx = root.innerHTML.indexOf("계획 분기 및 대상 환경");
  const ledgerIdx = root.innerHTML.indexOf("단계별 실행 계획 및 맞춤 옵션");
  const step1Idx = root.innerHTML.indexOf('data-plan-step="1"');
  const dnsOptIdx = root.innerHTML.indexOf("공용 IP DNS 도메인 레이블");
  const step2Idx = root.innerHTML.indexOf('data-plan-step="2"');
  const step3Idx = root.innerHTML.indexOf('data-plan-step="3"');
  assert.ok(branchIdx !== -1 && ledgerIdx > branchIdx);
  // Step 1's tailored DNS option is embedded directly inside Step 1 BEFORE Step 2 & Step 3!
  assert.ok(step1Idx > ledgerIdx && dnsOptIdx > step1Idx && step2Idx > dnsOptIdx && step3Idx > step2Idx);
  assert.equal((root.innerHTML.match(/data-plan-step="/g) || []).length, 3);
  assert.match(root.innerHTML, /copy-pip-web/);
  assert.match(root.innerHTML, /copy-waf-web/);
  assert.match(root.innerHTML, /copy-agw-web/);

  // Branching decision: switching shareable WAF Policy to "share" immediately branches the plan from 3 steps -> 2 steps!
  await panel.click({
    target: {
      closest: (sel) => sel === "[data-shareable-choice]"
        ? { dataset: { shareableChoice: "share", shareableId: wafId }, disabled: false }
        : null,
    },
  });
  assert.equal((root.innerHTML.match(/data-plan-step="/g) || []).length, 2);
  assert.doesNotMatch(root.innerHTML, /copy-waf-web/);
  assert.match(root.innerHTML, /원본 공유 유지: waf-web/);
  assert.match(root.innerHTML, /원본 공유 참조\(waf-web\)/);

  // Confirmed plan renders inside the same unified Step 03 ledger while keeping inline step options!
  panel.model.plan = {
    id: "p1", approvalSha256: "sha", expiresAt: "2026-11-23T00:00:00Z",
    actions: [
      { name: "copy-pip-web", sourceResourceId: pipId, resourceId: "/new-pip", wasPresent: false },
      { name: "copy-agw-web", sourceResourceId: agwId, resourceId: "/new-agw", wasPresent: false },
    ],
  };
  panel.renderEmbedded();
  assert.equal(panel.isStep3Expanded(), true);
  assert.match(root.innerHTML, /2단계 확정/);
  assert.match(root.innerHTML, /공용 IP DNS 도메인 레이블/);
  assert.match(root.innerHTML, /복제 실행/);

  await panel.click({ target: { closest: (sel) => sel === "[data-restore-step-toggle]" ? { dataset: { restoreStepToggle: "3" }, disabled: false } : null } });
  assert.equal(panel.isStep3Expanded(), false);
  assert.match(root.innerHTML, /id="restore-step-body-3" hidden/);
  await panel.click({ target: { closest: (sel) => sel === "[data-restore-step-toggle]" ? { dataset: { restoreStepToggle: "3" }, disabled: false } : null } });
  assert.equal(panel.isStep3Expanded(), true);

  // Editing prefix invalidates confirmed plan in-place without re-rendering ledger inputs and updates preview names live
  panel.input({ target: { id: "bundle-prefix", value: "dr" } });
  assert.equal(panel.model.plan, null);
  assert.equal(panel.planStale, true);
  assert.match(statusSlot.innerHTML, /옵션 변경됨 · 확정 전 미리보기/);
  assert.equal(adjZone.innerHTML, "");
  assert.match(footerZone.innerHTML, /변경 사항으로 복제 계획 확정/);
  assert.equal(previewNode.textContent, "dr-agw-web");
  assert.equal(optionNameNode.textContent, "dr-pip-web");
});

test("plan-derived inline step options cover Storage global FQDN preview and AKS nodeResourceGroup override", () => {
  const saId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Storage/storageAccounts/alertbotdatast";
  const aksId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.ContainerService/managedClusters/aks-prod";
  const graph = {
    nodes: [
      {
        id: saId, name: "alertbotdatast", label: "Storage Account",
        resourceType: "microsoft.storage/storageaccounts", location: "koreacentral", restoreSupported: true,
        cloneHints: { globalUniqueNaming: { domainSuffix: ".blob.core.windows.net", rule: "3~24자 소문자·숫자" } },
      },
      {
        id: aksId, name: "aks-prod", label: "AKS Cluster",
        resourceType: "microsoft.containerservice/managedclusters", location: "koreacentral", restoreSupported: true,
        cloneHints: { aksNodeResourceGroup: "MC_rg1_aks-prod_koreacentral" },
      },
    ],
    edges: [],
    addresses: [],
  };
  const fqdnEl = { dataset: { fqdnPreviewFor: saId.toLowerCase(), fqdnSuffix: ".blob.core.windows.net" }, textContent: "" };
  const root = { innerHTML: "", querySelector: () => null, querySelectorAll: (s) => (s === "[data-fqdn-preview-for]" ? [fqdnEl] : []) };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true, embedded: true, intent: "clone", graph, root,
    state: { runs: [{ id: "run1", capturedAt: "2026-11-22T07:00:00Z" }], current: {}, workspace: { subscription: "s1", resourceGroup: "rg1" } },
    targets: { loading: false, loaded: true, error: "", enabled: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "운영 구독" }], groups: { s1: [{ name: "rg1", location: "koreacentral" }] } },
    model: {
      runId: "run1", selected: [saId, aksId], includeRelated: true, excludedRelated: [],
      mode: "clone", clonePrefix: "dr", targetSubscription: "", targetGroup: "", targetLocation: "",
      smartNames: {}, smartAksNodeRgs: { [aksId.toLowerCase()]: "MC_rg1_dr-aks-prod_koreacentral" },
      deferredPortal: { [`aks-nrg:${aksId.toLowerCase()}`]: false },
      referenceBindings: {}, ticket: "", reason: "", overridesText: "",
      plan: null, result: null, error: "", busy: false,
    },
  });
  panel.renderEmbedded();
  assert.match(root.innerHTML, /dralertbotdatast\.blob\.core\.windows\.net/);
  assert.match(root.innerHTML, /AKS 노드 리소스 그룹 이름/);
  const payload = bundleReviewInput(panel.model, graph);
  assert.ok(payload.overrides.some((o) => o.path === "properties.nodeResourceGroup" && o.value === "MC_rg1_dr-aks-prod_koreacentral"));
  panel.input({ target: { id: "bundle-prefix", value: "stg" } });
  assert.equal(fqdnEl.textContent, "stgalertbotdatast.blob.core.windows.net");
});

test("completed restore or clone renders safe Azure Portal resource links for primary and companion targets", () => {
  const sub = "11111111-1111-1111-1111-111111111111";
  const tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
  const lbId = `/subscriptions/${sub}/resourceGroups/rg-net/providers/Microsoft.Network/loadBalancers/copy-lb`;
  const poolId = `${lbId}/backendAddressPools/bepool-api`;
  const pipId = `/subscriptions/${sub}/resourceGroups/rg-net/providers/Microsoft.Network/publicIPAddresses/copy-pip`;

  assert.equal(
    azurePortalResourceUrl(poolId, tid),
    `https://portal.azure.com/#@${tid}/resource/subscriptions/${sub}/resourceGroups/rg-net/providers/Microsoft.Network/loadBalancers/copy-lb/overview`,
  );
  assert.equal(
    azurePortalResourceUrl(lbId),
    `https://portal.azure.com/#resource/subscriptions/${sub}/resourceGroups/rg-net/providers/Microsoft.Network/loadBalancers/copy-lb/overview`,
  );
  for (const unsafe of ["", "javascript:alert(1)", "/subscriptions/not-a-uuid/resourceGroups/rg/providers/A/B/c", `${lbId}?evil=1`, `${lbId}#frag`]) {
    assert.equal(azurePortalResourceUrl(unsafe), "");
  }

  const links = portalTargetLinks({
    mode: "clone",
    safetyRunId: "safety-1",
    resourceIds: [pipId, lbId, poolId],
    primaryResourceIds: [lbId],
  }, tid);
  assert.equal(links.length, 2);
  assert.deepEqual(links.map((item) => [item.name, item.primary]), [
    ["copy-lb", true],
    ["copy-pip", false],
  ]);

  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    state: { workspace: { tenantId: tid } },
    model: {
      result: {
        mode: "clone",
        safetyRunId: "safety-run-1",
        resourceIds: [pipId, lbId, poolId],
        primaryResourceIds: [lbId],
      },
    },
  });
  const html = panel.resultView();
  assert.match(html, /복제 완료/);
  assert.match(html, /Azure 포털에서 열기 · copy-lb/);
  assert.match(html, /copy-pip.*Public IP/);
  assert.match(html, /target="_blank" rel="noopener noreferrer"/);
  assert.equal((html.match(/class="[^"]*portal-link"/g) || []).length, 2);
});

test("checkbox toggles switch properties and sub-elements between setup input and post-completion Portal configuration", async () => {
  const subSrc = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/vnet1/subnets/snet-agw";
  const agwId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/applicationGateways/agw-main";
  const pipId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/publicIPAddresses/pip-main";
  const richGraph = {
    nodes: [
      {
        id: agwId, name: "agw-main", label: "Application Gateway", location: "koreacentral",
        resourceType: "microsoft.network/applicationgateways", restoreSupported: true,
        cloneHints: {
          staticFrontends: [{ name: "priv", privateIPAddress: "10.0.1.10", subnetId: subSrc, requiresStatic: true }],
          agwBackendPools: [{ name: "appPool", targets: ["10.0.2.5"] }],
          pfxCertificates: ["cert-tls"],
        },
      },
      {
        id: pipId, name: "pip-main", label: "Public IP", location: "koreacentral",
        resourceType: "microsoft.network/publicipaddresses", restoreSupported: true,
        cloneHints: { dnsLabel: "contoso-main" },
      },
    ],
    edges: [
      { from: agwId, to: pipId, kind: "reference", relation: "required", relationClass: "exclusive" },
      { from: agwId, to: subSrc, referenceId: subSrc, kind: "shared", relationClass: "shared-infra" },
    ],
    addresses: [],
  };

  const root = { innerHTML: "", querySelector: () => null, querySelectorAll: () => [] };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    graph: richGraph,
    root,
    state: { runs: [{ id: "run1" }], current: {}, workspace: { subscription: "s1", resourceGroup: "rg1" } },
    targets: {
      loading: false, loaded: true, error: "", enabled: true, currentSubscription: "s1",
      subscriptions: [{ subscriptionId: "s1", name: "운영 구독" }],
      groups: { s1: [{ name: "rg1", location: "koreacentral" }] },
      networks: { s1: [{ id: "v1", name: "vnet1", resourceGroup: "rg1", location: "koreacentral", subnets: [{ id: subSrc, name: "snet-agw", addressPrefixes: ["10.0.1.0/24"] }] }] },
    },
    model: {
      runId: "run1", selected: [agwId], includeRelated: true, excludedRelated: [],
      mode: "clone", clonePrefix: "copy", targetSubscription: "", targetGroup: "", targetLocation: "",
      smartNames: {}, smartDnsLabels: {}, smartPrivateIps: {}, smartPoolIps: {}, smartAgwPools: {},
      smartKeyVaultCerts: {}, deferredPortal: {}, configuredCerts: {},
      referenceBindings: {}, ticket: "", reason: "", overridesText: "", ack: true,
      plan: null, result: null, error: "", busy: false,
    },
  });

  panel.render();
  // PFX cert starts unchecked ("완료 후 포털 설정"), while static IP / DNS / AGW pool start checked ("설정 중 입력")
  assert.match(root.innerHTML, /data-defer-toggle="ip:/);
  assert.match(root.innerHTML, /data-defer-toggle="dns:/);
  assert.match(root.innerHTML, /data-defer-toggle="agwpool:/);
  assert.match(root.innerHTML, /data-defer-toggle="cert:/);
  assert.match(root.innerHTML, /완료 후 포털 설정/);
  assert.doesNotMatch(root.innerHTML, /\sstyle="/);

  // Uncheck static IP, DNS label, and AGW backend pool so ALL are deferred to Portal after clone!
  const ipItemKey = `ip:${agwId.toLowerCase()}::priv`;
  const dnsItemKey = `dns:${pipId.toLowerCase()}`;
  const agwPoolKey = `agwpool:${agwId.toLowerCase()}::apppool`;
  for (const toggleKey of [ipItemKey, dnsItemKey, agwPoolKey]) {
    await panel.change({ target: { dataset: { deferToggle: toggleKey }, checked: false } });
  }

  const deferredInput = bundleReviewInput(panel.model, richGraph);
  assert.equal(deferredInput.overrides, undefined);
  assert.equal(deferredInput.deferredPortal.length, 4);
  assert.deepEqual(
    deferredInput.deferredPortal.map((d) => d.kind).sort(),
    ["agw-pool", "dns-label", "private-ip", "ssl-cert"],
  );

  // Re-check AGW pool and edit backend targets right during setup
  await panel.change({ target: { dataset: { deferToggle: agwPoolKey }, checked: true } });
  panel.input({ target: { dataset: { smartAgwPool: `${agwId.toLowerCase()}::apppool` }, value: "10.0.9.10, dr.contoso.com" } });
  const immediateInput = bundleReviewInput(panel.model, richGraph);
  assert.deepEqual(immediateInput.overrides, [{
    resourceId: agwId,
    path: "properties.backendAddressPools[name=appPool].properties.backendAddresses",
    value: [{ ipAddress: "10.0.9.10" }, { fqdn: "dr.contoso.com" }],
  }]);
});

test("background execution renders live server progress across menu remounts and surfaces portalTodos on completion", async () => {
  let startedPayload = null;
  const root = { innerHTML: "", querySelector: () => null, querySelectorAll: () => [] };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    graph,
    root,
    state: { runs: [{ id: "run1" }], current: {}, workspace: { subscription: "s1", resourceGroup: "rg1" } },
    targets: { loading: false, loaded: true, error: "", enabled: false, currentSubscription: "s1", subscriptions: [], groups: {} },
    startBackground: async (actionName, payload) => {
      startedPayload = { actionName, payload };
      return {
        id: "bg-job-1", action: actionName, status: "Running", phase: "applying", operationMode: "clone",
        totalCount: 2, completedCount: 1, currentResourceName: "copy-agw",
        steps: [
          { name: "copy-pip", status: "applied" },
          { name: "copy-agw", status: "applying" },
        ],
      };
    },
    model: {
      ...model(), mode: "clone", clonePrefix: "copy",
      plan: { id: "plan-bg", approvalSha256: "sha-bg", actions: [] },
      approved: false, confirmGroup: "", result: null, error: "", busy: false,
    },
  });

  await panel.click({ target: { closest: () => ({ dataset: { bundle: "execute" }, disabled: false }) } });
  assert.equal(startedPayload.actionName, "bundle-restore");
  assert.equal(panel.model.busy, false);
  assert.match(root.innerHTML, /class="bundle-progress"/);
  assert.match(root.innerHTML, /서버 단독 수행 · 메뉴 이동 및 브라우저 종료 안전/);
  assert.match(root.innerHTML, /copy-agw/);
  assert.doesNotMatch(root.innerHTML, /\sstyle="/);

  // Simulate job completion with Portal follow-up items
  panel.setJobOutcome({
    id: "bg-job-1", action: "bundle-restore", status: "Succeeded",
    result: {
      mode: "clone", safetyRunId: "safety-bg-1",
      resourceIds: ["/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg1/providers/Microsoft.Network/applicationGateways/copy-agw"],
      portalTodos: [{ resource: "copy-agw", title: "SSL/TLS 인증서 및 수신기 (cert-tls)", portalGuide: "포털 › Application Gateway › SSL 인증서에서 등록" }],
    },
  });
  assert.doesNotMatch(root.innerHTML, /class="bundle-progress"/);
  assert.match(root.innerHTML, /Azure 포털 직접 설정 항목 \(1건\)/);
  assert.match(root.innerHTML, /cert-tls/);
});

test("clone naming supports prefix, suffix, sequence number, and direct custom names with companion auto-sync", async () => {
  assert.equal(nextSequenceToken("agw-prod-01"), "02");
  assert.equal(nextSequenceToken("vm-web-009"), "010");
  assert.equal(nextSequenceToken("vnet-v2"), "02");
  assert.equal(applySequenceName("agw-prod-01", "05"), "agw-prod-05");
  assert.equal(applySequenceName("vnet-v2", "03"), "vnet-v2-03");
  assert.equal(stepSequenceToken("02", 1), "03");
  assert.equal(stepSequenceToken("01", -1), "01");

  const agwId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/applicationGateways/agw-prod-01";
  const pipId = "/subscriptions/s1/resourceGroups/rg1/providers/Microsoft.Network/publicIPAddresses/pip-agw-prod-01";
  const cloneGraph = {
    nodes: [
      {
        id: agwId, name: "agw-prod-01", label: "Application Gateway", location: "koreacentral",
        resourceType: "microsoft.network/applicationgateways", restoreSupported: true, cloneHints: {},
      },
      {
        id: pipId, name: "pip-agw-prod-01", label: "Public IP", location: "koreacentral",
        resourceType: "microsoft.network/publicipaddresses", restoreSupported: true,
        cloneHints: { dnsLabel: "shop-prod-01" },
      },
    ],
    edges: [{ from: agwId, to: pipId, kind: "reference", relation: "required", relationClass: "exclusive" }],
    addresses: [],
  };
  const baseClone = {
    runId: "run1", selected: [agwId], includeRelated: true, excludedRelated: [],
    mode: "clone", ticket: "", reason: "", ack: true,
    targetSubscription: "", targetGroup: "", targetLocation: "",
  };

  // 1) Suffix mode
  const suffixInput = bundleReviewInput({ ...baseClone, cloneNameMode: "suffix", cloneSuffix: "dr" }, cloneGraph);
  assert.equal(suffixInput.clonePrefix, undefined);
  assert.deepEqual(suffixInput.overrides, [
    { resourceId: agwId, path: "name", value: "agw-prod-01-dr" },
    { resourceId: pipId, path: "name", value: "pip-agw-prod-01-dr" },
    { resourceId: pipId, path: "properties.dnsSettings.domainNameLabel", value: "shop-prod-01-dr" },
  ]);
  assert.throws(() => bundleReviewInput({ ...baseClone, cloneNameMode: "suffix", cloneSuffix: "" }, cloneGraph), /접미사가 필요/);

  // 2) Sequence mode: replaces trailing -01 and rejects identical -01 in same RG
  const seqInput = bundleReviewInput({ ...baseClone, cloneNameMode: "sequence", cloneSequence: "02" }, cloneGraph);
  assert.equal(seqInput.clonePrefix, undefined);
  assert.deepEqual(seqInput.overrides, [
    { resourceId: agwId, path: "name", value: "agw-prod-02" },
    { resourceId: pipId, path: "name", value: "pip-agw-prod-02" },
    { resourceId: pipId, path: "properties.dnsSettings.domainNameLabel", value: "shop-prod-02" },
  ]);
  assert.throws(() => bundleReviewInput({ ...baseClone, cloneNameMode: "sequence", cloneSequence: "01" }, cloneGraph), /다른 일련 번호/);

  // 3) Direct custom name mode: interactive mode switch + live companion name & DNS derivation
  const root = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() { return []; },
    querySelector() { return null; },
  };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    root, alive: true, embedded: true, intent: "clone", graph: cloneGraph,
    state: { workspace: { subscription: "s1", resourceGroup: "rg1" }, runs: [], current: {} },
    targets: { loaded: true, loading: false, error: "", enabled: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "Sub 1" }], groups: { s1: [{ name: "rg1", location: "koreacentral" }] }, networks: { s1: [] }, networkLoading: {} },
    model: {
      ...baseClone, cloneNameMode: "prefix", clonePrefix: "copy", cloneSuffix: "copy", cloneSequence: "",
      directNames: {}, smartNames: {}, smartDnsLabels: {}, smartPrivateIps: {}, smartPoolIps: {}, smartAgwPools: {},
      smartKeyVaultCerts: {}, deferredPortal: {}, configuredCerts: {}, referenceBindings: {}, customBindingModes: {},
      plan: null, result: null, error: "", busy: false,
    },
  });
  panel.render();
  assert.match(root.innerHTML, /새 리소스 이름 지정 방식/);
  assert.match(root.innerHTML, /data-clone-name-mode="suffix"/);
  assert.match(root.innerHTML, /data-clone-name-mode="sequence"/);
  assert.match(root.innerHTML, /data-clone-name-mode="direct"/);

  // Switch to sequence -> auto-detects 02 from agw-prod-01
  await panel.click({ target: { closest: (sel) => sel === "[data-clone-name-mode]" ? { dataset: { cloneNameMode: "sequence" }, disabled: false } : null } });
  assert.equal(panel.model.cloneNameMode, "sequence");
  assert.equal(panel.model.cloneSequence, "02");
  assert.equal(resolveCloneTargetName(cloneGraph.nodes[0], panel.model), "agw-prod-02");

  // Switch to direct -> typing primary name updates untouched companion name automatically
  await panel.click({ target: { closest: (sel) => sel === "[data-clone-name-mode]" ? { dataset: { cloneNameMode: "direct" }, disabled: false } : null } });
  assert.equal(panel.model.cloneNameMode, "direct");
  panel.input({ target: { dataset: { directName: agwId }, value: "agw-korea-blue" } });
  assert.equal(panel.model.directNames[agwId.toLowerCase()], "agw-korea-blue");
  assert.equal(panel.model.directNames[pipId.toLowerCase()], "pip-agw-korea-blue");

  const directInput = bundleReviewInput(panel.model, cloneGraph);
  assert.equal(directInput.clonePrefix, undefined);
  assert.deepEqual(directInput.overrides.filter((o) => o.path === "name"), [
    { resourceId: agwId, path: "name", value: "agw-korea-blue" },
    { resourceId: pipId, path: "name", value: "pip-agw-korea-blue" },
  ]);
  assert.ok(suggestCloneDnsLabel("shop-prod-01", panel.model, "pip-agw-korea-blue", "pip-agw-prod-01").includes("agw-korea-blue"));
});

test("Foundry Agent plan pipeline, live step-feedback revisions, evolved memories, and Storage Account naming render cleanly", () => {
  const saNode = {
    id: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/stprodvault01",
    name: "stprodvault01",
    resourceType: "microsoft.storage/storageaccounts",
    label: "Storage Account",
    icon: "storage",
    location: "koreacentral",
    restoreSupported: true,
    cloneHints: {},
  };
  assert.equal(resolveCloneTargetName(saNode, { cloneNameMode: "prefix", clonePrefix: "dr" }), "drstprodvault01");

  const root = {
    innerHTML: "",
    addEventListener() {},
    querySelectorAll() { return []; },
    querySelector() { return null; },
    insertAdjacentHTML(_pos, html) { this.innerHTML = html + this.innerHTML; },
  };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    root,
    alive: true,
    embedded: true,
    intent: "restore",
    timezone: "Asia/Seoul",
    graph: { nodes: [saNode], edges: [], addresses: [] },
    state: { workspace: { subscription: "11111111-1111-1111-1111-111111111111", resourceGroup: "rg" }, runs: [], current: {} },
    model: {
      runId: "r1",
      selected: [saNode.id],
      includeRelated: true,
      excludedRelated: [],
      mode: "update",
      immutableConflict: "keep-current",
      overridesText: "",
      ticket: "",
      reason: "",
      ack: true,
      confirmGroup: "",
      approved: true,
      busy: false,
      error: "",
      plan: {
        id: "p-agent",
        approvalSha256: "sha",
        expiresAt: "2026-11-15T12:00:00Z",
        actions: [{ resourceId: saNode.id, sourceResourceId: saNode.id, name: "stprodvault01", wasPresent: true, adjustments: [], warnings: [] }],
        agentPlan: {
          planVersion: 1,
          engineMode: "foundry-agent",
          model: "gpt-4.1",
          strategy: "Foundry Agent가 리소스 특성 및 진화 메모리를 반영했습니다.",
          recalledMemories: [{ kind: "api_version_override", resourceType: "microsoft.storage/storageaccounts", summary: "API 2025-01-01 사용" }],
          steps: [{ step: 1, resourceId: saNode.id, name: "stprodvault01", label: "Storage Account", operation: "update", apiVersion: "2025-01-01", rationale: "TLS 설정 복원", preconditions: ["안전 백업 확인"], verification: "드리프트 0건 확인", status: "planned" }],
          revisions: [],
          timeline: [],
        },
      },
      result: null,
    },
    activeJob: null,
  });
  panel.render();
  assert.doesNotMatch(root.innerHTML, /class="agent-engine-badge/);
  assert.equal(panel.model.plan.agentPlan.model, "gpt-4.1");
  assert.match(root.innerHTML, /이전 실행에서 학습된 진화 메모리 1건/);
  assert.match(root.innerHTML, /data-bundle="agent-memory"/);

  // Simulate live background execution with dynamic plan revision v2
  panel.setActiveJob({
    id: "job-agent-live",
    action: "bundle-restore",
    operationMode: "update",
    status: "Running",
    phase: "adapting-plan",
    totalCount: 1,
    completedCount: 0,
    currentResourceName: "stprodvault01",
    steps: [{ resourceId: saNode.id, name: "stprodvault01", status: "applying", revised: true }],
    agent: {
      planVersion: 2,
      engineMode: "foundry-agent",
      model: "gpt-4.1",
      steps: [{
        step: 1,
        resourceId: saNode.id,
        name: "stprodvault01",
        label: "Storage Account",
        apiVersion: "2025-01-01",
        status: "running",
        revised: true,
        attempts: 2,
        revisionSummary: "stprodvault01: 미지원·읽기전용 속성 제외",
        feedback: [{ code: "ReadOnlyProperty", httpStatus: 400, message: "Property is read-only" }],
      }],
      revisions: [{ version: 2, kind: "drop-readonly-field", summary: "미지원·읽기전용 속성 제외", reason: "신규 읽기 전용 속성 자동 제외", at: "2026-11-15T01:05:00Z" }],
      timeline: [{ at: "2026-11-15T01:04:00Z", title: "계획 수립", detail: "초기 계획" }, { at: "2026-11-15T01:05:00Z", title: "계획 v2 자동 수정", detail: "속성 제외" }],
    },
  });
  assert.match(root.innerHTML, /계획 v2 \(보정됨\)/);
  assert.match(root.innerHTML, /피드백 취합 및 실시간 계획 수정/);
  assert.match(root.innerHTML, /계획 수정 재실행/);

  // Simulate completion with newly saved self-evolving memory
  panel.setJobOutcome({
    id: "job-agent-live",
    action: "bundle-restore",
    status: "Succeeded",
    result: {
      status: "Succeeded",
      mode: "update",
      safetyRunId: "20261115T010600Z-abcdef123456",
      primaryResourceIds: [saNode.id],
      resourceIds: [saNode.id],
      agent: {
        planVersion: 2,
        engineMode: "foundry-agent",
        model: "gpt-4.1",
        steps: [{ step: 1, status: "succeeded" }],
        revisions: [{ version: 2, kind: "drop-readonly-field", summary: "미지원·읽기전용 속성 제외", reason: "자동 제외" }],
        newMemories: [{ kind: "drop_field", resourceType: "microsoft.storage/storageaccounts", summary: "읽기전용 속성 자동 제외 학습됨" }],
      },
    },
  });
  assert.match(root.innerHTML, /신규 자가 진화 메모리 1건이 Blob 저장소에 축적되었습니다/);
});

test("AI agent pre-analysis gate shows waiting message and hides step 03 until target analysis finishes", async () => {
  const saId = "/subscriptions/s1/resourceGroups/rg-prod/providers/Microsoft.Storage/storageAccounts/stprodvault01";
  const saGraph = {
    nodes: [{
      id: saId,
      name: "stprodvault01",
      label: "Storage Account",
      icon: "storage",
      resourceType: "microsoft.storage/storageaccounts",
      location: "koreacentral",
      restoreSupported: true,
      parentId: null,
      excluded: [],
      tags: {},
      cloneHints: {
        globallyUniqueName: {
          domainSuffix: ".blob.core.windows.net",
          rule: "전역 고유 3~24자 소문자 영문·숫자",
        },
      },
    }],
    edges: [],
    addresses: [],
  };

  let resolveAnalyze = null;
  const analyzeCalls = [];
  const notices = [];
  const root = {
    innerHTML: "",
    addEventListener: () => {},
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const panel = new BundlePanel(root, {
    embedded: true,
    intent: "clone",
    api: {
      bundleAnalyze: (input) => {
        analyzeCalls.push(input);
        return new Promise((resolve) => { resolveAnalyze = resolve; });
      },
    },
    state: {
      workspace: { subscription: "s1", subscriptionName: "Sub-Prod" },
      current: { [saId.toLowerCase()]: { status: "present" } },
      runs: [{ id: "run-pre-1", status: "Captured", capturedAt: "2026-11-15T01:00:00Z", snapshots: [] }],
    },
    model: {
      runId: "run-pre-1",
      selected: [saId],
      includeRelated: true,
      excludedRelated: [],
      mode: "clone",
      cloneNameMode: "prefix",
      clonePrefix: "dr",
    },
    notify: (notice) => notices.push(notice),
  });

  // Before AI Agent resolves: waiting message is shown, and Step 03 MUST NOT be rendered yet.
  assert.equal(analyzeCalls.length, 1);
  assert.deepEqual(analyzeCalls[0], {
    runId: "run-pre-1",
    resourceIds: [saId],
    intent: "clone",
    clonePrefix: "dr",
  });
  assert.match(root.innerHTML, /id="agent-preanalysis-wait"/);
  assert.match(root.innerHTML, /AI 에이전트가 복제 대상 리소스를 분석하고 있습니다/);
  assert.match(root.innerHTML, /잠시만 기다려 주세요/);
  assert.doesNotMatch(root.innerHTML, /id="restore-step-3"/);
  assert.equal(notices.at(-1)?.key, "agent-preanalysis");
  assert.equal(notices.at(-1)?.level, "progress");

  // Resolve AI Agent pre-analysis with custom model + harness metadata + discovered option
  const targetId = "/subscriptions/s1/resourceGroups/rg-prod/providers/Microsoft.Storage/storageAccounts/drstprodvault01";
  resolveAnalyze({
    runId: "run-pre-1",
    intent: "clone",
    resolvedMode: "clone",
    includeRelated: true,
    excludedRelated: [],
    graph: saGraph,
    targets: {
      enabled: true,
      currentSubscription: "s1",
      subscriptions: [{ subscriptionId: "s1", name: "Sub-Prod" }],
      resourceGroups: [{ id: "/subscriptions/s1/resourceGroups/rg-prod", name: "rg-prod", location: "koreacentral" }],
      virtualNetworks: [],
    },
    prefilled: { smartDnsLabels: {}, smartPrivateIps: {} },
    analysis: {
      planVersion: 1,
      engineMode: "foundry-agent",
      provider: "foundry",
      model: "o4-mini",
      harnessVersion: "2.0",
      loopTurns: 2,
      strategy: "전역 고유 스토리지 계정 이름과 신규 API 커스텀 도메인 충돌을 사전 분리합니다.",
      steps: [{
        step: 1,
        resourceId: targetId,
        sourceResourceId: saId,
        name: "drstprodvault01",
        resourceType: "microsoft.storage/storageaccounts",
        label: "Storage Account",
        operation: "clone",
        apiVersion: "2025-08-01",
        status: "planned",
        risk: "low",
        rationale: "독립 스토리지 계정을 새 전역 고유 이름으로 생성합니다.",
        preconditions: ["전역 이름 중복 없음 확인"],
        verification: "provisioningState=Succeeded 확인",
      }],
      discoveredOptions: [{
        id: "dyn-custom-domain",
        resourceId: saId,
        step: 1,
        path: "properties.customDomain.name",
        title: "신규 API 커스텀 도메인 호스트명",
        currentValue: "files.contoso.com",
        suggestedValue: "dr-files.contoso.com",
        reason: "원본 스토리지 계정에 이미 바인딩된 커스텀 도메인 충돌을 피하기 위해 다른 도메인을 입력하거나 포털 후속 설정으로 전환하세요.",
        deferredHint: "커스텀 도메인 없이 스토리지 계정을 먼저 생성하고 완료 후 포털에서 CNAME 검증 후 연결합니다",
        defaultMode: "input",
        source: "ai-agent",
      }],
      recalledMemories: [],
    },
    initialPlan: {
      id: "plan-pre-1",
      mode: "clone",
      expiresAt: "2026-11-15T02:00:00Z",
      actions: [{
        step: 1,
        resourceId: targetId,
        sourceResourceId: saId,
        name: "drstprodvault01",
        resourceType: "microsoft.storage/storageaccounts",
        apiVersion: "2025-08-01",
        wasPresent: false,
      }],
      adjustments: [],
      agentPlan: null,
    },
  });
  await new Promise((r) => setTimeout(r, 0));

  // The simplified plan keeps analysis and discovered options, without metadata badges.
  assert.doesNotMatch(root.innerHTML, /id="agent-preanalysis-wait"/);
  assert.match(root.innerHTML, /id="restore-step-3"/);
  assert.doesNotMatch(root.innerHTML, /class="agent-engine-badge|하네스 v2\.0|Storage 계획 저장됨/);
  assert.equal(panel.agentAnalysis.model, "o4-mini");
  assert.equal(panel.agentAnalysis.harnessVersion, "2.0");
  assert.match(root.innerHTML, /신규 API 커스텀 도메인 호스트명 · AI 에이전트 도출/);
  assert.match(root.innerHTML, /data-smart-dynopt="dyn-custom-domain"/);
  assert.equal(notices.at(-1)?.key, "agent-preanalysis");
  assert.equal(notices.at(-1)?.level, "info");

  // Immediate override vs portal deferral on AI-discovered dynamic option
  const immediatePayload = bundleReviewInput(panel.model, saGraph);
  assert.ok((immediatePayload.overrides || []).some(
    (ov) => ov.resourceId === saId && ov.path === "properties.customDomain.name" && ov.value === "dr-files.contoso.com",
  ));
  panel.model.deferredPortal["dynopt:dyn-custom-domain"] = true;
  const deferredPayload = bundleReviewInput(panel.model, saGraph);
  assert.ok(!(deferredPayload.overrides || []).some((ov) => ov.path === "properties.customDomain.name"));
  assert.ok((deferredPayload.deferredPortal || []).some(
    (dp) => dp.resourceId === saId && dp.kind === "dynamic-option" && dp.target === "properties.customDomain.name",
  ));

  // Switching action to restore re-enters AI pre-analysis waiting gate before showing restore Step 03
  let resolveRestoreAnalyze = null;
  panel.api.bundleAnalyze = (input) => {
    analyzeCalls.push(input);
    return new Promise((resolve) => { resolveRestoreAnalyze = resolve; });
  };
  const switchPromise = panel.setPlanContext({
    runId: "run-pre-1",
    resourceIds: [saId],
    intent: "restore",
    defaultRestoreMode: "update",
  });
  assert.match(root.innerHTML, /id="agent-preanalysis-wait"/);
  assert.match(root.innerHTML, /AI 에이전트가 복원 대상 리소스를 분석하고 있습니다/);
  assert.doesNotMatch(root.innerHTML, /id="restore-step-3"/);
  resolveRestoreAnalyze({
    runId: "run-pre-1",
    intent: "restore",
    resolvedMode: "update",
    includeRelated: false,
    excludedRelated: [],
    graph: saGraph,
    targets: null,
    prefilled: {},
    analysis: {
      planVersion: 1,
      engineMode: "adaptive-local",
      harnessVersion: "2.0",
      strategy: "기존 스토리지 계정을 안전 백업 후 복원합니다.",
      steps: [{
        step: 1,
        resourceId: saId,
        sourceResourceId: saId,
        name: "stprodvault01",
        resourceType: "microsoft.storage/storageaccounts",
        label: "Storage Account",
        operation: "update",
        apiVersion: "2025-08-01",
        status: "planned",
        rationale: "안전 백업 후 형상을 업데이트합니다.",
      }],
      discoveredOptions: [],
      recalledMemories: [],
    },
    initialPlan: {
      id: "plan-restore-1",
      mode: "update",
      expiresAt: "2026-11-15T02:00:00Z",
      actions: [{
        step: 1,
        resourceId: saId,
        sourceResourceId: saId,
        name: "stprodvault01",
        resourceType: "microsoft.storage/storageaccounts",
        apiVersion: "2025-08-01",
        wasPresent: true,
      }],
      adjustments: [],
    },
  });
  await switchPromise;
  assert.doesNotMatch(root.innerHTML, /id="agent-preanalysis-wait"/);
  assert.match(root.innerHTML, /id="restore-step-3"/);
  assert.match(root.innerHTML, /복원 계획 및 옵션/);
  panel.destroy();
});

test("co-executed backup resource scope excludes the primary target resource and its direct companions", async () => {
  const kvId = "/subscriptions/s1/resourceGroups/AOAI-STUDY-RG/providers/Microsoft.KeyVault/vaults/kv-azureaia676025102465";
  const stId = "/subscriptions/s1/resourceGroups/AOAI-STUDY-RG/providers/Microsoft.Storage/storageAccounts/ststudyvault01";
  const nsgId = "/subscriptions/s1/resourceGroups/AOAI-STUDY-RG/providers/Microsoft.Network/networkSecurityGroups/nsg-study-01";
  const pipCompanionId = "/subscriptions/s1/resourceGroups/AOAI-STUDY-RG/providers/Microsoft.Network/publicIPAddresses/pip-kv-companion";

  // 1. Run with ONLY primary + direct companion -> extra bundle scope control is hidden completely
  const companionOnlyGraph = {
    nodes: [
      { id: kvId, name: "kv-azureaia676025102465", label: "Key Vault", icon: "shield", resourceType: "microsoft.keyvault/vaults", restoreSupported: true, parentId: null, excluded: [], tags: {}, cloneHints: {} },
      { id: pipCompanionId, name: "pip-kv-companion", label: "Public IP Address", icon: "globe", resourceType: "microsoft.network/publicipaddresses", restoreSupported: true, parentId: null, excluded: [], tags: {}, cloneHints: {} },
    ],
    edges: [{ from: kvId, to: pipCompanionId, kind: "reference", relation: "required", relationClass: "exclusive", path: "properties.pip.id" }],
    addresses: [],
  };
  const singlePanel = Object.create(BundlePanel.prototype);
  Object.assign(singlePanel, {
    alive: true,
    embedded: true,
    intent: "clone",
    graph: companionOnlyGraph,
    state: { workspace: { subscription: "s1" }, current: {}, scopes: [], resources: [] },
    model: {
      runId: "run-1",
      primaryResourceIds: [kvId],
      selected: [kvId],
      includeRelated: true,
      excludedRelated: [],
      mode: "clone",
      cloneNameMode: "prefix",
      clonePrefix: "copy",
      targetGroup: "RG-AIFOUNDRY-POC",
    },
  });
  assert.equal(singlePanel.extraBundleBranchHtml(""), "");

  // 2. Run with primary target + 2 other independent resources -> primary target NEVER appears in extra scope bar or modal!
  const multiGraph = {
    nodes: [
      ...companionOnlyGraph.nodes,
      { id: stId, name: "ststudyvault01", label: "Storage Account", icon: "storage", resourceType: "microsoft.storage/storageaccounts", restoreSupported: true, parentId: null, excluded: [], tags: {}, cloneHints: {} },
      { id: nsgId, name: "nsg-study-01", label: "Network Security Group", icon: "shield", resourceType: "microsoft.network/networksecuritygroups", restoreSupported: true, parentId: null, excluded: [], tags: {}, cloneHints: {} },
    ],
    edges: companionOnlyGraph.edges,
    addresses: [],
  };

  let capturedDialog = null;
  const dialogListeners = new Map();
  const fakeDialog = {
    open: false,
    dataset: {},
    ownerDocument: { querySelector: () => null },
    addEventListener(type, fn) {
      const list = dialogListeners.get(type) || [];
      list.push(fn);
      dialogListeners.set(type, list);
    },
    querySelector(sel) {
      if (sel === "#dialog-actions") {
        return {
          set innerHTML(val) { capturedDialog.actionsHtml = val; },
          get innerHTML() { return capturedDialog?.actionsHtml || ""; },
        };
      }
      return null;
    },
    querySelectorAll: () => [],
  };
  const root = { innerHTML: "", querySelector: () => null, querySelectorAll: () => [] };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    root,
    graph: multiGraph,
    dialogElement: fakeDialog,
    openDialog: (title, bodyHtml, actionsHtml) => {
      fakeDialog.open = true;
      capturedDialog = { title, bodyHtml, actionsHtml };
    },
    closeDialog: () => { fakeDialog.open = false; },
    state: {
      workspace: { subscription: "s1", subscriptionName: "Lab-Internal" },
      current: { [kvId.toLowerCase()]: { status: "present" } },
      scopes: [],
      resources: [],
    },
    targets: { enabled: true, loaded: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "Lab-Internal" }], groups: { s1: [{ name: "RG-AIFOUNDRY-POC", location: "koreacentral" }] }, networks: {} },
    model: {
      runId: "run-1",
      primaryResourceIds: [kvId],
      selected: [kvId],
      includeRelated: true,
      excludedRelated: [],
      mode: "clone",
      cloneNameMode: "prefix",
      clonePrefix: "copy",
      targetGroup: "RG-AIFOUNDRY-POC",
    },
  });

  // Initial bar: must NOT list kv-azureaia676025102465 or pip-kv-companion; shows empty prompt for the 2 other candidates
  const initialBar = panel.extraBundleBranchHtml("");
  assert.doesNotMatch(initialBar, /kv-azureaia676025102465/);
  assert.doesNotMatch(initialBar, /pip-kv-companion/);
  assert.match(initialBar, /추가로 선택된 다른 리소스 없음/);
  assert.match(initialBar, /다른 리소스 2개 중 선택 가능/);

  // Open picker modal: kv-azureaia676025102465 & pip-kv-companion are completely absent from modal list; 0 items checked
  panel.openExtraResourcesModal();
  assert.ok(capturedDialog);
  assert.doesNotMatch(capturedDialog.bodyHtml, /kv-azureaia676025102465/);
  assert.doesNotMatch(capturedDialog.bodyHtml, /pip-kv-companion/);
  assert.match(capturedDialog.bodyHtml, /ststudyvault01/);
  assert.match(capturedDialog.bodyHtml, /nsg-study-01/);
  assert.match(capturedDialog.actionsHtml, /선택된 리소스 <strong>0<\/strong>개/);
  // Apply button stays enabled even at 0 (allowEmpty: true)
  assert.doesNotMatch(capturedDialog.actionsHtml, /data-picker-action="apply"\s+disabled/);

  // Simulate user checking ststudyvault01 and clicking apply
  for (const fn of dialogListeners.get("change") || []) {
    fn({
      target: {
        closest: (sel) => (sel === "[data-picker-check]"
          ? { dataset: { pickerCheck: stId }, checked: true, disabled: false, closest: () => ({ classList: { toggle: () => {} } }) }
          : null),
      },
    });
  }
  for (const fn of dialogListeners.get("click") || []) {
    fn({ target: { closest: (sel) => (sel === "[data-picker-action]" ? { dataset: { pickerAction: "apply" } } : null) } });
  }
  assert.deepEqual(panel.model.selected, [kvId, stId]);

  // After selecting ststudyvault01: extra bar shows ONLY ststudyvault01 (never kv-azureaia676025102465!) + reset button
  const withExtraBar = panel.extraBundleBranchHtml("");
  assert.doesNotMatch(withExtraBar, /kv-azureaia676025102465/);
  assert.match(withExtraBar, /ststudyvault01/);
  assert.match(withExtraBar, /추가 1개/);
  assert.match(withExtraBar, /data-bundle="clear-extra-resources"/);

  // Clicking inline clear-extra-resources resets selection back to [kvId] only
  await panel.click({
    target: {
      closest: (sel) => (sel === "[data-bundle]" ? { dataset: { bundle: "clear-extra-resources" }, disabled: false } : null),
    },
  });
  assert.deepEqual(panel.model.selected, [kvId]);
  assert.match(panel.extraBundleBranchHtml(""), /추가로 선택된 다른 리소스 없음/);
});

test("execution failure renders live Azure diagnosis card and 1-click AI replan with Storage Account evolution badges", async () => {
  const kvId = "/subscriptions/s1/resourceGroups/rg-src/providers/Microsoft.KeyVault/vaults/kv-prod-01";
  const graph = {
    nodes: [{
      id: kvId,
      name: "kv-prod-01",
      label: "Key Vault",
      icon: "shield",
      resourceType: "microsoft.keyvault/vaults",
      location: "koreacentral",
      restoreSupported: true,
      parentId: null,
      excluded: [],
      tags: {},
      cloneHints: {},
    }],
    edges: [],
    addresses: [],
  };

  const analyzePayloads = [];
  const root = { innerHTML: "", addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    timezone: "Asia/Seoul",
    generation: 1,
    preAnalyzing: false,
    root,
    graph,
    state: {
      workspace: { subscription: "s1", subscriptionName: "Sub-Prod" },
      current: { [kvId.toLowerCase()]: { status: "present" } },
      scopes: [],
      resources: [],
      runs: [{ id: "run-kv", status: "Captured", capturedAt: "2026-12-07T02:00:00Z", snapshots: [] }],
    },
    targets: { enabled: true, loaded: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "Sub-Prod" }], groups: { s1: [] }, networks: {} },
    model: {
      runId: "run-kv",
      primaryResourceIds: [kvId],
      selected: [kvId],
      includeRelated: true,
      excludedRelated: [],
      mode: "clone",
      cloneNameMode: "prefix",
      clonePrefix: "copy",
      plan: null,
      result: null,
      error: "",
      busy: false,
    },
    api: {
      bundleAnalyze: async (input) => {
        analyzePayloads.push(input);
        return {
          runId: "run-kv",
          intent: "clone",
          resolvedMode: "clone",
          includeRelated: true,
          excludedRelated: [],
          graph,
          targets: { enabled: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "Sub-Prod" }], resourceGroups: [], virtualNetworks: [] },
          prefilled: { clonePrefix: input.clonePrefix || "copy2" },
          analysis: {
            planVersion: 2,
            harnessVersion: "2.0",
            engineMode: "foundry-agent",
            provider: "foundry",
            model: "gpt-4.1",
            loopTurns: 1,
            strategy: "[오류·현재 상태 반영 재수립] VaultAlreadyExists 충돌 회피 접두사(copy2)로 복제 계획을 재수립했습니다.",
            planStore: {
              stored: true,
              cacheHit: false,
              blueprintGeneration: 2,
              blueprintMaturity: "battle-hardened",
            },
            steps: [{
              step: 1,
              resourceId: "/subscriptions/s1/resourceGroups/rg-src/providers/Microsoft.KeyVault/vaults/copy2-kv-prod-01",
              sourceResourceId: kvId,
              name: "copy2-kv-prod-01",
              label: "Key Vault",
              operation: "clone",
              apiVersion: "2024-11-01",
              rationale: "이름 중복을 해소한 독립 Key Vault 생성",
              risk: "low",
            }],
            discoveredOptions: [],
            recalledMemories: [],
          },
          initialPlan: {
            id: "plan-kv-replan-2",
            mode: "clone",
            expiresAt: "2026-12-07T10:00:00Z",
            actions: [{
              step: 1,
              resourceId: "/subscriptions/s1/resourceGroups/rg-src/providers/Microsoft.KeyVault/vaults/copy2-kv-prod-01",
              sourceResourceId: kvId,
              name: "copy2-kv-prod-01",
              resourceType: "microsoft.keyvault/vaults",
              apiVersion: "2024-11-01",
              wasPresent: false,
            }],
            adjustments: [],
          },
        };
      },
    },
  });

  // Simulate failed clone job outcome with live Azure probe & replanProposal
  panel.setJobOutcome({
    id: "11111111-aaaa-bbbb-cccc-222222222222",
    action: "bundle-restore",
    status: "Failed",
    safetyRunId: "20261207T080000Z-123456abcdef",
    error: "ARM HTTP 409: VaultAlreadyExists",
    errorCode: "ArmHttpError",
    replanProposal: {
      failedJobId: "11111111-aaaa-bbbb-cccc-222222222222",
      failedStep: { step: 1, name: "copy-kv-prod-01", resourceId: kvId, resourceType: "microsoft.keyvault/vaults" },
      errorCode: "VaultAlreadyExists",
      httpStatus: 409,
      errorMessage: "ARM HTTP 409: VaultAlreadyExists",
      liveSummary: "대상 미생성(타 테넌트 전역 이름 점유 확인) · 선행 완료 1개",
      alreadyAppliedResourceIds: ["/subscriptions/s1/resourceGroups/rg-src/providers/Microsoft.Network/publicIPAddresses/copy-pip-01"],
      suggestedClonePrefix: "copy2",
      operatorGuidance: "전역 고유 Key Vault 이름 중복이 확인되었습니다. 추천 접두사를 반영해 계획을 다시 수립하세요.",
    },
  });

  assert.match(root.innerHTML, /실행 중단 · 오류 및 현재 Azure 상태 진단/);
  assert.match(root.innerHTML, /VaultAlreadyExists/);
  assert.match(root.innerHTML, /선행 완료 1개 재사용 가능/);
  assert.match(root.innerHTML, /data-bundle="replan-from-failure"/);
  assert.match(root.innerHTML, /오류 · 현재 상태 반영하여 계획 다시 수립/);

  // Click [오류 · 현재 상태 반영하여 계획 다시 수립]
  await panel.click({
    target: {
      closest: (sel) => (sel === "[data-bundle]" ? { dataset: { bundle: "replan-from-failure" }, disabled: false } : null),
    },
  });

  assert.equal(analyzePayloads.length, 1);
  assert.equal(analyzePayloads[0].clonePrefix, "copy2");
  assert.equal(analyzePayloads[0].forceReplan, true);
  assert.equal(analyzePayloads[0].failureContext.failedJobId, "11111111-aaaa-bbbb-cccc-222222222222");
  assert.doesNotMatch(root.innerHTML, /data-bundle="replan-from-failure"/);
  assert.match(root.innerHTML, /copy2-kv-prod-01/);
  assert.doesNotMatch(root.innerHTML, /진화 계획 세대 v2/);
  assert.equal(panel.agentAnalysis.planStore.blueprintGeneration, 2);
  // Subsequent review payload also preserves failureContext so owned resources remain reusable
  const nextReviewPayload = bundleReviewInput(panel.model, graph);
  assert.equal(nextReviewPayload.failureContext?.failedJobId, "11111111-aaaa-bbbb-cccc-222222222222");
});

test("replanning a stopped clone keeps the names, the location and the scope the operator chose", async () => {
  const lbId = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/loadBalancers/lb";
  const ipId = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/publicIPAddresses/ip";
  const node = (id, resourceType) => ({ id, name: id.split("/").at(-1), resourceType, restoreSupported: true, parentId: null, cloneHints: {} });
  const graph = { nodes: [node(lbId, "microsoft.network/loadbalancers"), node(ipId, "microsoft.network/publicipaddresses")],
    edges: [{ from: lbId, to: ipId, kind: "reference" }], addresses: [] };
  const reviews = [];
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true, embedded: true, intent: "clone", timezone: "UTC", generation: 0, state: { current: {}, workspace: {} }, targets: null,
    root: { innerHTML: "", querySelector: () => null, querySelectorAll: () => [] },
    model: {
      runId: "run", selected: [lbId], primaryResourceIds: [lbId], includeRelated: true, excludedRelated: [ipId], mode: "clone",
      cloneNameMode: "direct", directNames: { [lbId.toLowerCase()]: "lb-dr" }, targetSubscription: "s1", targetGroup: "rg-dr",
      failureContext: { failedJobId: "11111111-aaaa-bbbb-cccc-222222222222" },
    },
    api: {
      bundleAnalyze: async () => ({ graph, resolvedMode: "clone", includeRelated: true, excludedRelated: [], prefilled: {},
        targets: { enabled: true, currentSubscription: "s1", resourceGroups: [], virtualNetworks: [] }, initialPlan: { id: "default-names", actions: [] } }),
      bundleReview: async (input) => { reviews.push(input); return { id: "chosen-names", actions: [] }; },
    },
  });
  await panel.load();
  assert.equal(panel.model.plan.id, "chosen-names");
  assert.equal(reviews.length, 1);
  assert.deepEqual([reviews[0].targetResourceGroup, reviews[0].excludedRelated], ["rg-dr", [ipId]]);
  assert.match(JSON.stringify(reviews[0].overrides), /lb-dr/);
});

test("Microsoft Learn MCP official doc references and status render in plan drawer, failure diagnosis, and memory modal", async () => {
  const { renderAgentMemoryDialogBody } = await import("../src/armbackup/ui_static/agent-visualizer.mjs");
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const icon = (name) => `<svg class="icon"><use href="#i-${name}"/></svg>`;

  const modalHtml = renderAgentMemoryDialogBody({
    foundryConfigured: true,
    agentName: "armbackup-restore-agent",
    modelDeployment: "gpt-4.1",
    learnedApiVersionCount: 2,
    learnedFieldRuleCount: 3,
    learnMcp: {
      enabled: true,
      endpoint: "https://learn.microsoft.com/api/mcp",
      clientActive: true,
      queryCount: 4,
    },
    planStore: { blueprintCount: 1, cachedPlanCount: 2, recentBlueprints: [] },
    recentMemories: [],
  }, { esc, icon, formatTime: (t) => t });
  assert.match(modalHtml, /Microsoft Learn MCP/);
  assert.match(modalHtml, /https:\/\/learn\.microsoft\.com\/api\/mcp/);
  assert.match(modalHtml, /조회 4회/);

  const stId = "/subscriptions/s1/resourceGroups/rg-src/providers/Microsoft.Storage/storageAccounts/stprod01";
  const stGraph = {
    nodes: [{
      id: stId,
      name: "stprod01",
      label: "Storage Account",
      icon: "storage",
      resourceType: "microsoft.storage/storageaccounts",
      location: "koreacentral",
      restoreSupported: true,
      parentId: null,
      excluded: [],
      tags: {},
      cloneHints: {},
    }],
    edges: [],
    addresses: [],
  };
  const root = { innerHTML: "", addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] };
  const panel = Object.create(BundlePanel.prototype);
  Object.assign(panel, {
    alive: true,
    embedded: true,
    intent: "clone",
    timezone: "Asia/Seoul",
    generation: 1,
    preAnalyzing: false,
    root,
    graph: stGraph,
    state: {
      workspace: { subscription: "s1", subscriptionName: "Sub-Prod" },
      current: { [stId.toLowerCase()]: { status: "present" } },
      scopes: [],
      resources: [],
      runs: [{ id: "run-st", status: "Captured", capturedAt: "2026-12-07T02:00:00Z", snapshots: [] }],
    },
    targets: { enabled: true, loaded: true, currentSubscription: "s1", subscriptions: [{ subscriptionId: "s1", name: "Sub-Prod" }], groups: { s1: [] }, networks: {} },
    agentAnalysis: {
      planVersion: 1,
      harnessVersion: "2.0",
      engineMode: "foundry-agent",
      provider: "foundry",
      model: "gpt-4.1",
      loopTurns: 2,
      strategy: "Microsoft Learn 공식 문서를 참조해 전역 고유 이름 제약을 확인했습니다.",
      steps: [],
      discoveredOptions: [],
      recalledMemories: [],
      learnReferences: [
        {
          title: "Storage account naming rules",
          url: "https://learn.microsoft.com/en-us/azure/storage/common/storage-account-overview",
          snippet: "Storage account names must be 3-24 lowercase letters and numbers.",
        },
        {
          title: "Untrusted domain must never render",
          url: "https://malicious.example.com/fake-doc",
          snippet: "Blocked",
        },
      ],
    },
    model: {
      runId: "run-st",
      primaryResourceIds: [stId],
      selected: [stId],
      includeRelated: true,
      excludedRelated: [],
      mode: "clone",
      cloneNameMode: "prefix",
      clonePrefix: "dr",
      plan: null,
      result: null,
      error: "",
      busy: false,
    },
  });

  panel.render();
  assert.doesNotMatch(root.innerHTML, /Learn MCP 참조 1건/);
  assert.match(root.innerHTML, /Microsoft Learn 공식 문서 1건/);
  assert.match(root.innerHTML, /Storage account naming rules/);
  assert.match(root.innerHTML, /https:\/\/learn\.microsoft\.com\/en-us\/azure\/storage\/common\/storage-account-overview/);
  assert.doesNotMatch(root.innerHTML, /malicious\.example\.com/);

  // Failure diagnosis card also renders verified Learn MCP troubleshooting links
  panel.setJobOutcome({
    id: "22222222-aaaa-bbbb-cccc-333333333333",
    action: "bundle-restore",
    status: "Failed",
    error: "ARM HTTP 409: StorageAccountAlreadyTaken",
    replanProposal: {
      failedJobId: "22222222-aaaa-bbbb-cccc-333333333333",
      failedStep: { step: 1, name: "drstprod01", resourceId: stId, resourceType: "microsoft.storage/storageaccounts" },
      errorCode: "StorageAccountAlreadyTaken",
      httpStatus: 409,
      errorMessage: "ARM HTTP 409: StorageAccountAlreadyTaken",
      liveSummary: "타 구독 전역 이름 점유 확인",
      suggestedClonePrefix: "dr2",
      operatorGuidance: "전역 고유 스토리지 계정 이름을 변경해 다시 계획을 수립하세요.",
      learnReferences: [
        {
          title: "Resolve storage account name errors",
          url: "https://learn.microsoft.com/en-us/azure/azure-resource-manager/troubleshooting/error-storage-account-name",
        },
      ],
    },
  });
  assert.match(root.innerHTML, /Microsoft Learn 공식 문서:/);
  assert.match(root.innerHTML, /Resolve storage account name errors/);
});

test("Procedure Runbook admin editor, rollback controls, and Flight Recorder API call trace modal render cleanly", async () => {
  const { createProcedureAdminState, renderProcedureAdminSection, renderFeedbackDetailDialogHtml } = await import("../src/armbackup/ui_static/procedure-admin.mjs");
  const { renderAgentResultSummary } = await import("../src/armbackup/ui_static/agent-visualizer.mjs");
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const icon = (name) => `<svg class="icon"><use href="#i-${name}"/></svg>`;

  const procState = {
    ...createProcedureAdminState(),
    selectedSlug: "microsoft.storage__storageaccounts",
    draftMarkdown: "# Storage Runbook\n```json armbackup-procedure\n{\"resourceType\":\"microsoft.storage/storageaccounts\"}\n```",
    dirty: true,
    overview: {
      procedures: [
        { slug: "microsoft.storage__storageaccounts", resourceType: "microsoft.storage/storageaccounts", title: "Storage Account 절차", revision: 2, source: "ai-evolved", preferredApiVersion: "2025-08-01", customized: true },
      ],
      recentExecutions: [
        {
          manifestBlob: "console/feedback/executions/2026/12/job-1/manifest.json",
          jobId: "33333333-4444-5555-6666-777777777777",
          mode: "clone",
          status: "Succeeded",
          startedAt: "2026-12-16T04:00:00Z",
          apiCallCount: 6,
          putCallCount: 2,
          errorCallCount: 1,
          llmInvoked: false,
          promotedProcedures: [{ resourceType: "microsoft.storage/storageaccounts", fromRevision: 1, toRevision: 2 }],
        },
      ],
    },
    detail: {
      slug: "microsoft.storage__storageaccounts",
      resourceType: "microsoft.storage/storageaccounts",
      title: "Storage Account 절차",
      revision: 2,
      source: "ai-evolved",
      hasSeed: true,
      spec: { apiPolicy: { preferredApiVersion: "2025-08-01" }, knownRemediations: [{ id: "r1" }] },
      history: [
        { blobName: "console/procedures/revisions/microsoft.storage__storageaccounts/r0001-seed.md", versionLabel: "r0001", actor: "seed", isCurrent: false },
      ],
    },
  };

  const sectionHtml = renderProcedureAdminSection(procState, null, { esc, icon, date: (t) => t, timezone: "KST", busy: false });
  assert.match(sectionHtml, /복원·복제 절차 Runbook 및 진화 피드백/);
  assert.match(sectionHtml, /AI 자동 진화 · v2 \(편집 중\)/);
  assert.match(sectionHtml, /data-action="admin-proc-save"/);
  assert.match(sectionHtml, /data-action="admin-proc-rollback"/);
  assert.match(sectionHtml, /data-action="admin-proc-reset-seed"/);
  assert.match(sectionHtml, /절차 Runbook \(LLM 미사용\)/);
  assert.doesNotMatch(sectionHtml, /style="/);

  const traceHtml = renderFeedbackDetailDialogHtml({
    manifest: {
      jobId: "33333333-4444-5555-6666-777777777777",
      mode: "clone",
      llmInvoked: true,
      llmTriggerReasons: ["unhandled-error:FuturePropertyRejected"],
      putCallCount: 2,
      errorCallCount: 1,
      promotedProcedures: [{ resourceType: "microsoft.storage/storageaccounts", fromRevision: 1, toRevision: 2, changes: ["stripPaths 추가"] }],
    },
    apiCalls: [
      { seq: 1, phase: "apply", step: 1, method: "PUT", path: "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/st1", apiVersion: "2025-08-01", httpStatus: 400, durationMs: 120, armError: { code: "FuturePropertyRejected", target: "properties.oldFlag", message: "Unsupported field" } },
      { seq: 2, phase: "apply", step: 1, method: "PUT", path: "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/st1", apiVersion: "2025-08-01", httpStatus: 200, durationMs: 210, provisioningState: "Succeeded", correlationId: "corr-abcdef123456" },
    ],
  }, { esc, date: (t) => t, timezone: "KST" });
  assert.match(traceHtml, /검증 완료 후 자동 승격된 절차 Runbook/);
  assert.match(traceHtml, /FuturePropertyRejected/);
  assert.match(traceHtml, /corr=corr-abcdef1/);
  assert.doesNotMatch(traceHtml, /style="/);

  const summaryHtml = renderAgentResultSummary({
    engineMode: "procedure-runbook",
    planVersion: 2,
    steps: [{ step: 1 }],
    revisions: [],
    promotedProcedures: [{ resourceType: "microsoft.storage/storageaccounts", fromRevision: 1, toRevision: 2, changes: ["preferredApiVersion 전환"] }],
  }, { esc, icon });
  assert.match(summaryHtml, /절차 Runbook · LLM 미사용/);
  assert.match(summaryHtml, /절차 Runbook 1건이 다음 리비전으로 자동 승격/);
});









