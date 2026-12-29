import assert from "node:assert/strict";
import test from "node:test";
import { RecoveryPanel, blockedReason, recoveryCardHtml, recoveryResultHtml } from "../src/armbackup/ui_static/recovery-panel.mjs";

const SUB = "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg/providers/Microsoft.Network";
const LB = `${SUB}/loadBalancers/lb`, NSG = `${SUB}/networkSecurityGroups/nsg`;
const record = (extra = {}) => ({
  jobId: "11111111-aaaa-bbbb-cccc-222222222222", choice: "apply", mode: "update", safetyRunId: "safety-1",
  startedAt: "s", stoppedAt: "t", interrupted: false, rootResourceIds: [LB, NSG], remaining: 1, revertable: 1, created: 0,
  failure: { name: "nsg", resourceId: NSG, errorCode: "ScopeLocked", errorMessage: "ARM HTTP 409: ScopeLocked" },
  resources: [
    { resourceId: LB, name: "lb", label: "Load Balancer", state: "applied" },
    { resourceId: NSG, name: "nsg", label: "NSG", state: "unchanged" },
  ],
  ...extra,
});
const view = (extra = {}) => ({ choice: "", review: null, loading: false, failed: false, agreed: false, overwrite: new Set(), turn: 0, ...extra });
const plan = { id: "p", approvalSha256: "h", confirmation: "sub", expiresAt: "e", mode: "update" };
const undo = { choice: "undo", plan, resources: [
  { resourceId: LB, name: "lb", label: "Load Balancer", state: "revert", unit: LB.toLowerCase(), diffs: [
    { path: "tags.owner", before: "net-team", after: null, beforePresent: true, afterPresent: false }] },
] };

function host(api = {}) {
  const errors = [], started = [];
  const panel = new RecoveryPanel({
    api, start: async (...input) => { started.push(input); }, replan() {}, closeReplan() {}, canReplan: () => true, replanning: () => false,
    onKept() {}, onDetail() {}, onLogs() {}, onError: (error) => errors.push(error.message),
    busy: () => false, tenantId: () => "", time: (value) => value, doc: { activeElement: null, getElementById: () => null },
  });
  const body = { innerHTML: "", querySelectorAll: () => [], querySelector: () => null };
  panel.mount({ innerHTML: "", children: [{ textContent: "" }, body], addEventListener() {}, contains: () => false, querySelector: () => null });
  return { panel, body, errors, started };
}

test("a stopped restore offers three choices, selects none and never offers a deletion", () => {
  const html = recoveryCardHtml(record(), view());
  assert.deepEqual([...html.matchAll(/type="radio"[^>]+value="(\w+)"/g)].map((match) => match[1]), ["continue", "undo", "keep"]);
  assert.doesNotMatch(html, / checked|recovery-confirm/);
  assert.match(html, /읽기 전용\(ReadOnly\) 잠금/);
  const clone = recoveryCardHtml(record({ mode: "clone", revertable: 0, created: 1, resources: [
    { resourceId: LB, name: "copy-lb", label: "Load Balancer", state: "created" },
  ] }), view());
  assert.match(clone, /value="undo"[^>]+disabled/);
  assert.match(clone, /새로 만든 리소스는 삭제하지 않습니다/);
  assert.match(clone, /href="https:\/\/portal\.azure\.com\/[^"]+loadBalancers\/lb\/overview"/);
  assert.doesNotMatch(html + clone, /<button[^>]*>[^<]*삭제/);
});

test("changing existing resources needs one confirmation; a clone and keeping need none", () => {
  const reviewed = view({ choice: "undo", review: undo });
  assert.match(blockedReason(record(), reviewed, false), /체크하면/);
  assert.match(recoveryCardHtml(record(), reviewed), /aria-disabled="true">1개 되돌리기/);
  assert.equal(blockedReason(record(), { ...reviewed, agreed: true }, false), "");
  assert.match(blockedReason(record(), { ...reviewed, agreed: true }, true), /진행 중인 작업/);
  const create = { choice: "continue", plan, resources: [{ resourceId: NSG, name: "nsg", label: "NSG", state: "create" }] };
  assert.equal(blockedReason(record({ mode: "clone" }), view({ choice: "continue", review: create }), false), "");
  assert.equal(blockedReason(record(), view({ choice: "keep" }), false), "");
});

test("a resource changed after the stop is overwritten only when the operator asks for it", async () => {
  const requests = [];
  const { panel, body } = host({
    recoveries: async () => ({ pending: [record()] }),
    reviewRecovery: async (input) => {
      requests.push(input);
      return input.overwriteChanged ? undo
        : { ...undo, plan: null, reason: "확인이 필요한 리소스만 남았습니다.", resources: [{ ...undo.resources[0], state: "changed" }] };
    },
  });
  await panel.load();
  await panel.choose(panel.record, "undo");
  assert.match(body.innerHTML, /멈춘 뒤 다른 곳에서 바뀜/);
  assert.doesNotMatch(body.innerHTML, /recovery-confirm/);
  panel.change({ dataset: { recoveryOverwrite: LB.toLowerCase() }, checked: true });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(requests.map((input) => input.overwriteChanged), [undefined, [LB.toLowerCase()]]);
  assert.match(body.innerHTML, /data-recovery-overwrite="[^"]+" checked/);
  assert.match(body.innerHTML, /1개 되돌리기/);
});

test("a slow answer for an earlier choice never replaces the current one", async () => {
  const waiting = [];
  const { panel, started } = host({
    recoveries: async () => ({ pending: [record({ mode: "clone" })] }),
    reviewRecovery: () => new Promise((resolve) => waiting.push(resolve)),
  });
  await panel.load();
  const slow = panel.choose(panel.record, "undo"), latest = panel.choose(panel.record, "continue");
  const forward = { choice: "continue", plan: { ...plan, id: "forward" }, resources: [{ resourceId: NSG, name: "nsg", label: "NSG", state: "create" }] };
  waiting[1](forward); await latest;
  waiting[0](undo); await slow;
  await panel.confirm(panel.record);
  assert.deepEqual(started, [[forward.plan, { choice: "continue", jobId: panel.record.jobId }]]);
});

test("a failed check keeps the choice and can be repeated", async () => {
  let fail = true;
  const { panel, body, errors } = host({
    recoveries: async () => ({ pending: [record()] }),
    reviewRecovery: async () => { if (fail) throw new Error("ARM denied"); return undo; },
  });
  await panel.load();
  await panel.choose(panel.record, "undo");
  assert.deepEqual(errors, ["ARM denied"]);
  assert.match(body.innerHTML, /value="undo"[^>]+checked/);
  assert.match(body.innerHTML, /data-recovery="retry"/);
  fail = false;
  await panel.check(panel.record);
  assert.match(body.innerHTML, /1개 되돌리기/);
});

test("an undo reports the resources it leaves behind", () => {
  const html = recoveryResultHtml({ mode: "update", safetyRunId: "s", primaryResourceIds: [LB], resourceIds: [LB],
    recovery: { choice: "undo", created: [{ resourceId: NSG, name: "nsg-new" }] } });
  assert.match(html, /되돌리기 완료/);
  assert.match(html, /남아 있는 새 리소스 1개/);
  assert.match(html, /Azure 리소스를 삭제하지 않습니다/);
  assert.match(html, /nsg-new/);
});
