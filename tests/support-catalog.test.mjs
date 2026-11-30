import assert from "node:assert/strict";
import test from "node:test";
import { SUPPORTED_RESOURCES, officialPolicyTypes, legacyPolicyTypes, relatedPolicyResources, resourceBackupCompanions } from "../src/armbackup/ui_static/support-catalog.mjs";
import { DemoStore, savePolicy, DemoError } from "../src/armbackup/ui_static/model.mjs";

test("official choices are fixed even with no instances and exclude contained or experimental types", () => {
  const labels = SUPPORTED_RESOURCES.map((entry) => entry.label);
  assert.deepEqual(labels.slice(0, 2), ["Application Gateway", "Load Balancer"]);
  assert.ok(labels.length >= 15);
  assert.ok(labels.includes("Virtual Machine"));
  assert.ok(labels.includes("AKS Cluster"));
  assert.ok(labels.includes("Storage Account"));
  const types = SUPPORTED_RESOURCES.map((entry) => entry.type);
  assert.ok(!types.includes("microsoft.network/publicipaddresses"));
  assert.ok(!types.includes("microsoft.network/loadbalancers/backendaddresspools"));
  assert.deepEqual(officialPolicyTypes([types[0].toUpperCase(), "microsoft.network/publicipaddresses"]), [types[0]]);
  assert.deepEqual(legacyPolicyTypes([...types, "microsoft.network/publicipaddresses"]), ["microsoft.network/publicipaddresses"]);
});

test("each selectable resource type describes related and dependent resources in consistent English type names", () => {
  const allCompanions = SUPPORTED_RESOURCES.map(resourceBackupCompanions);
  const [agw, lb] = allCompanions;
  assert.equal(agw.relatedText, "Public IP · WAF Policy");
  assert.equal(agw.dependentText, "Listener · Backend Pool · HTTP Settings · Routing Rule · Health Probe");
  assert.equal(lb.relatedText, "Public IP");
  assert.equal(lb.dependentText, "Backend Pool · Load Balancing Rule · Health Probe");
  for (const entry of allCompanions) {
    if (entry.relatedText !== "없음") assert.doesNotMatch(entry.relatedText, /[가-힣]/);
    if (entry.dependentText !== "없음") assert.doesNotMatch(entry.dependentText, /[가-힣]/);
  }
  assert.deepEqual(resourceBackupCompanions({}), { relatedText: "없음", dependentText: "없음" });
});

test("the preview accepts official types without fabricating instances and preserves old backups", () => {
  const memory = new Map();
  const store = new DemoStore({ getItem: (key) => memory.get(key) || null, setItem: (key, value) => memory.set(key, value) });
  const originalRuns = structuredClone(store.state.runs);
  const policy = { ...store.state.policy, types: SUPPORTED_RESOURCES.map((entry) => entry.type) };
  savePolicy(store, policy);
  assert.deepEqual(store.state.runs, originalRuns);
  assert.throws(() => savePolicy(store, { ...policy, types: ["microsoft.network/publicipaddresses"] }), DemoError);
});

test("effective targets include referenced public IPs and contained pools but not shared networks", () => {
  const type = SUPPORTED_RESOURCES[1].type;
  const resources = [
    { id: "/lb", type }, { id: "/lb/backendAddressPools/http", type: type + "/backendaddresspools" },
    { id: "/ip", type: "microsoft.network/publicipaddresses" },
    { id: "/vnet", type: "microsoft.network/virtualnetworks" },
    { id: "/other-ip", type: "microsoft.network/publicipaddresses" },
  ];
  const current = { "/lb": { raw: { properties: {
    frontendIPConfigurations: [{ publicIPAddress: { id: "/IP" } }], virtualNetwork: { id: "/vnet" },
  } } } };
  assert.deepEqual(relatedPolicyResources(resources, current, [resources[0]]).map((resource) => resource.id),
    ["/lb", "/lb/backendAddressPools/http", "/ip"]);
});
