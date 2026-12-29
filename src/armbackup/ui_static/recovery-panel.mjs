// A restore or clone that stopped after its first Azure write. Nothing is rolled back or deleted
// automatically: the operator continues the plan, undoes what changed, or keeps it as it is.
import { azurePortalResourceUrl, jobProgressHtml, jobResultHtml } from "./bundle-panel.mjs";
import { renderDiffWorkbenchHtml } from "./diff-view.mjs";
import { translateReasonFragment } from "./issue-diagnostics.mjs";
import { scrollRestoreSectionIntoView } from "./restore-target.mjs";

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
const key = (value) => String(value || "").toLowerCase();

const STOPPED = {
  applied: ["적용됨", "verified"],
  created: ["새로 만듦", "verified"],
  partial: ["일부만 적용", "status-warning"],
  unchanged: ["바뀌지 않음", "unverified"],
  waiting: ["시작 전", "unverified"],
  absent: ["만들지 못함", "status-critical"],
  unknown: ["확인 필요", "status-warning"],
};
const NEXT = {
  apply: "계획대로 적용",
  create: "새로 만들기",
  skip: "이미 적용되어 건너뜀",
  revert: "작업 전 설정으로 되돌리기",
  unchanged: "작업 전 설정과 같음",
  created: "삭제하지 않고 남김",
  missing: "지금은 없어서 되돌리지 않음",
  changed: "멈춘 뒤 다른 곳에서 바뀜",
  unsure: "이 작업이 바꿨는지 확인할 수 없음",
  unsupported: "되돌릴 수 없음",
};
const WRITES = new Set(["apply", "create", "revert"]);

function headline(record) {
  if (record.choice === "undo") return "되돌리기가 중간에 멈췄습니다";
  if (record.choice === "continue") return "이어서 진행하던 작업이 중간에 멈췄습니다";
  return record.mode === "clone" ? "복제가 중간에 멈췄습니다" : "복원이 중간에 멈췄습니다";
}

function subject(record) {
  const [first = "", ...rest] = record.rootResourceIds;
  return `${first.split("/").at(-1)}${rest.length ? ` 외 ${rest.length}개` : ""} ${record.mode === "clone" ? "복제" : "복원"}`;
}

function choicesOf(record) {
  const undoing = record.choice === "undo";
  const upTo = record.interrupted ? "최대 " : "";
  const kept = record.created ? " 새로 만든 리소스는 삭제하지 않습니다." : "";
  return [
    {
      value: "continue",
      title: undoing ? "원래 작업 이어서 진행" : "이어서 진행",
      text: !record.remaining
        ? "계획한 설정이 모두 적용되어 있습니다. 다시 검증하고 작업을 마칩니다."
        : `${undoing ? "되돌리기를 그만두고 처음 승인한 계획에서" : "승인한 계획에서 아직"} 적용하지 않은 ${upTo}${record.remaining}개를 적용합니다.`,
    },
    {
      value: "undo",
      title: undoing ? "되돌리기 계속" : "되돌리기",
      disabled: !record.revertable,
      text: record.revertable
        ? `이 작업이 바꾼 ${upTo}${record.revertable}개를 작업 전 설정으로 되돌립니다.${kept}`
        : `${undoing ? "이미 작업 전 설정과 같습니다." : "되돌릴 설정 변경이 없습니다."}${kept}`,
    },
    { value: "keep", title: "그대로 두기", text: "지금 상태를 유지하고 이 작업을 닫습니다." },
  ];
}

function choicesHtml(record, view, busy) {
  return `<fieldset class="clone-scenario-section" ${busy ? "disabled" : ""}>
    <legend class="plan-subsection-title">자동으로 되돌리지 않았습니다. 어떻게 처리할까요?</legend>
    <div class="clone-scenario-choices">${choicesOf(record).map((choice) => `<div class="clone-scenario-choice">
      <label><input type="radio" name="recovery-choice" id="recovery-${choice.value}" value="${choice.value}" aria-labelledby="recovery-${choice.value}-title" aria-describedby="recovery-${choice.value}-text" ${view.choice === choice.value ? "checked" : ""} ${choice.disabled ? "disabled" : ""}>
      <span class="recovery-choice-text"><strong id="recovery-${choice.value}-title">${choice.title}</strong><small id="recovery-${choice.value}-text">${choice.text}</small></span></label>
    </div>`).join("")}</div>
    ${busy ? '<p class="field-hint">진행 중인 작업이 끝나면 선택할 수 있습니다.</p>' : ""}
  </fieldset>`;
}

function resourcesHtml(record, view, tenantId) {
  const stopped = new Map(record.resources.map((item) => [key(item.resourceId), item.state]));
  const review = view.review;
  const rows = review
    ? [...review.resources].sort((a, b) => Number(WRITES.has(b.state)) - Number(WRITES.has(a.state)))
    : record.resources;
  const asked = new Set();
  const failedId = key(record.failure?.resourceId);
  const html = rows.map((item, index) => {
    const failedHere = key(item.resourceId) === failedId, before = stopped.get(key(item.resourceId));
    const [label, tone] = STOPPED[before] || STOPPED.unknown;
    const next = review && (review.plan || !WRITES.has(item.state)) ? `<span class="recovery-next">${icon("arrow")}${NEXT[item.state] || esc(item.state)}${item.note ? ` · ${esc(item.note)}` : ""}</span>` : "";
    const asks = item.unit && !asked.has(item.unit) && (["changed", "unsure"].includes(item.state) || view.overwrite.has(item.unit));
    if (asks) asked.add(item.unit);
    const consent = asks
      ? `<label class="check-label"><input type="checkbox" id="recovery-overwrite-${index}" data-recovery-overwrite="${esc(item.unit)}" ${view.overwrite.has(item.unit) ? "checked" : ""}>지금 설정을 작업 전 값으로 덮어씁니다.</label>`
      : "";
    const url = before === "created" ? azurePortalResourceUrl(item.resourceId, tenantId) : "";
    const diffs = item.diffs?.length && item.state !== "unsupported"
      ? `<details class="recovery-diffs" data-diffs="${esc(item.resourceId)}"><summary>달라지는 값 ${item.diffs.length}${item.truncated ? "+" : ""}개 보기</summary>${renderDiffWorkbenchHtml(item.diffs, {
        truncated: item.truncated,
        leftTitle: view.choice === "undo" ? "작업 전 값" : "적용할 값",
        rightTitle: "현재 값",
        ariaLabel: `${item.name}에서 달라지는 값`,
      })}</details>`
      : "";
    return `<li>
      <div class="recovery-item">
        <span><strong>${esc(item.name)}</strong> <small>${esc(item.label)}</small></span>
        ${review && before === "unknown" ? "" : `<span class="side-badge ${failedHere ? "status-critical" : tone}">${failedHere ? `실패 · ${before === "applied" ? "설정은 계획과 같음" : label}` : label}</span>`}
        ${next}
        ${url ? `<a class="agent-learn-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer" aria-label="${esc(item.name)} 포털에서 열기">${icon("external")}포털에서 열기</a>` : ""}
      </div>
      ${consent}${diffs}
    </li>`;
  }).join("");
  return `<div class="plan-subsection">
    <h3 class="plan-subsection-title">리소스 ${rows.length}개</h3>
    <ul class="plan-flat-list">${html}</ul>
  </div>`;
}

// Why the button cannot run yet, or "" when it can.
export function blockedReason(record, view, busy) {
  if (busy) return "진행 중인 작업이 끝나면 실행할 수 있습니다.";
  if (view.loading) return "지금 상태를 다시 확인하고 있습니다.";
  if (needsConsent(record, view) && !view.agreed) return "바뀌는 내용을 확인하고 체크하면 실행할 수 있습니다.";
  return "";
}

const writes = (view) => (view.review?.resources || []).filter((item) => WRITES.has(item.state)).length;
const needsConsent = (record, view) => view.choice !== "keep" && record.mode !== "clone" && writes(view) > 0;

function confirmHtml(record, view, busy, label, extra = "") {
  const reason = blockedReason(record, view, busy);
  return `<div class="plan-execute-row">${extra}<small class="field-hint" id="recovery-reason">${reason}</small><button type="button" class="button primary" id="recovery-confirm" data-recovery="confirm" aria-describedby="recovery-reason" ${reason ? 'aria-disabled="true"' : ""}>${label}</button></div>`;
}

function footerHtml(record, view, { busy, canReplan, time }) {
  if (view.choice === "keep") {
    return `<p class="recovery-note">Azure 리소스는 바뀌지 않습니다. 닫은 뒤에는 이 작업을 이어서 진행하거나 되돌릴 수 없습니다.</p>
      ${confirmHtml(record, view, busy, "그대로 두고 닫기")}`;
  }
  if (view.failed) {
    return `<div class="plan-execute-row"><span class="field-hint">지금 상태를 확인하지 못했습니다.</span><button type="button" class="button" id="recovery-retry" data-recovery="retry">다시 확인</button></div>`;
  }
  if (!view.review) return `<div class="operation-strip"><span class="spinner" aria-hidden="true"></span>지금 Azure 상태를 확인하고 있습니다.</div>`;
  const { plan, reason } = view.review;
  const forward = view.choice === "continue";
  const replan = forward && canReplan
    ? `<button type="button" class="button ${plan ? "ghost" : "primary"}" id="recovery-replan" data-recovery="replan">계획 다시 세우기</button>`
    : "";
  if (!plan) {
    const closed = forward && !canReplan ? " 복제 옵션은 이 브라우저에 남아 있지 않습니다. 그대로 두고 닫은 뒤 새 이름으로 복제하세요." : "";
    return `<p class="decision-alert" role="note">${icon("alert")}<span>${esc(reason)}${closed}</span></p>${replan ? `<div class="plan-execute-row">${replan}</div>` : ""}`;
  }
  const count = writes(view);
  const agree = needsConsent(record, view)
    ? `<label class="check-label"><input type="checkbox" id="recovery-agree" ${view.agreed ? "checked" : ""}>${count}개 리소스의 실제 설정을 ${forward ? "계획대로" : "작업 전 설정으로"} 바꿉니다.</label>`
    : "";
  const label = !count ? "검증하고 마치기" : forward ? `${count}개 이어서 적용` : `${count}개 되돌리기`;
  return `${agree}
    <p class="recovery-note">적용하기 직전에 안전 백업을 새로 만듭니다. 이 확인 결과는 ${time(plan.expiresAt)}까지 유효합니다.</p>
    ${confirmHtml(record, view, busy, label, replan)}`;
}

function choosingHtml(record, view, options) {
  return `${choicesHtml(record, view, options.busy)}
      ${resourcesHtml(record, view, options.tenantId)}
      ${view.choice ? `<div class="recovery-footer" aria-busy="${view.loading}">${footerHtml(record, view, options)}</div>` : ""}`;
}

export function recoveryCardHtml(record, view, {
  others = [], busy = false, canReplan = false, replanning = false, tenantId = "", time = (value) => value,
} = {}) {
  const failure = record.failure || {};
  const cause = record.interrupted
    ? "서버가 다시 시작되어 어디까지 적용했는지 확인하지 못했습니다. 처리 방법을 고르면 지금 상태를 확인합니다."
    : translateReasonFragment(failure.errorMessage || failure.errorCode);
  return `<section class="panel recovery-card" aria-labelledby="recovery-title">
    <div class="panel-header"><h2 class="panel-title" id="recovery-title" tabindex="-1">${icon("alert")}${headline(record)}</h2>
      <span class="side-badge status-warning">처리 방법 선택 필요</span></div>
    <div class="panel-body recovery-body">
      <div>
        <p class="recovery-cause">${failure.name ? `<strong>${esc(failure.name)}</strong> · ` : ""}${esc(cause)}</p>
        <p class="recovery-note">${record.stoppedAt ? `${time(record.stoppedAt)} 중단` : `${time(record.startedAt)} 시작`} · 작업 <code>${esc(record.jobId.slice(0, 8))}</code> · 안전 백업 <code>${esc(record.safetyRunId)}</code>${record.interrupted ? "" : ` <button type="button" class="button small" id="recovery-detail" data-recovery="detail">원인 자세히</button>`}</p>
      </div>
      ${replanning
        ? `<div class="plan-execute-row"><span class="recovery-note">아래 3단계에서 계획을 다시 세우고 있습니다. 실행하면 이 작업을 이어서 진행합니다.</span><button type="button" class="button" id="recovery-reselect" data-recovery="reselect">처리 방법 다시 선택</button></div>`
        : choosingHtml(record, view, { busy, canReplan, tenantId, time })}
      ${others.length ? `<div class="plan-subsection"><h3 class="plan-subsection-title">처리 방법을 정하지 않은 다른 작업 ${others.length}건</h3><div class="recovery-others">${others.map((item) => `<button type="button" class="button small" data-recovery-open="${esc(item.jobId)}">${esc(subject(item))} · ${time(item.stoppedAt || item.startedAt)}</button>`).join("")}</div></div>` : ""}
    </div>
  </section>`;
}

export function recoveryResultHtml(result, tenantId = "") {
  const undone = result.recovery?.choice === "undo";
  const created = result.recovery?.created || [];
  return jobResultHtml({ ...result, agent: null }, {
    tenantId,
    heading: undone ? "되돌리기 완료 · 작업 전 설정과 같은지 확인됨" : "",
    extraHtml: created.length
      ? `<div class="plan-subsection"><h3 class="plan-subsection-title">남아 있는 새 리소스 ${created.length}개</h3>
        <p class="recovery-note">이 콘솔은 Azure 리소스를 삭제하지 않습니다. 필요하지 않으면 Azure 포털에서 확인한 뒤 직접 삭제하세요.</p>
        <div class="recovery-others">${created.map((item) => `<a class="button small portal-link" href="${esc(azurePortalResourceUrl(item.resourceId, tenantId))}" target="_blank" rel="noopener noreferrer">${icon("external")}${esc(item.name)}</a>`).join("")}</div></div>`
      : "",
  });
}

export class RecoveryPanel {
  // ``start`` submits an approved plan, ``replan`` opens the plan form for a stopped job.
  constructor({ doc = globalThis.document, ...host }) {
    Object.assign(this, host, { doc });
    this.root = null; this.pending = []; this.views = new Map(); this.activeId = "";
    this.job = null; this.result = null; this.unread = false;
  }

  get record() {
    return this.pending.find((item) => item.jobId === this.activeId) || this.pending[0] || null;
  }

  view(id) {
    if (!this.views.has(id)) this.views.set(id, { choice: "", review: null, loading: false, failed: false, agreed: false, overwrite: new Set(), turn: 0 });
    return this.views.get(id);
  }

  mount(root) {
    this.root = root;
    root.innerHTML = '<p class="sr-only" role="status"></p><div></div>';
    root.addEventListener("change", (event) => this.change(event.target));
    root.addEventListener("click", (event) => this.click(event.target));
    this.render();
  }

  async load() {
    try {
      this.pending = (await this.api.recoveries()).pending;
      this.unread = false;
    } catch (error) {
      this.unread = true;
      this.onError(error);
    }
    const known = new Set(this.pending.map((item) => item.jobId));
    for (const id of this.views.keys()) if (!known.has(id)) this.views.delete(id);
    this.render();
  }

  // Progress of a job that continues or undoes a stopped one.
  setJob(job) {
    this.job = job;
    this.result = null;
    this.render();
  }

  async finish(job) {
    this.job = null;
    this.result = job.status === "Succeeded" ? job.result : null;
    this.views.delete(job.recovery?.jobId);
    await this.load();
  }

  // Redraw only when another part of the page changed what the operator can do here.
  sync() {
    if (this.hostState() !== this.shownState) this.render();
  }

  hostState() {
    return `${this.busy()} ${this.record ? this.replanning(this.record) : ""}`;
  }

  clearResult() {
    this.result = null;
    this.render();
  }

  focus() {
    this.root?.querySelector("#recovery-result, #recovery-title")?.focus({ preventScroll: true });
    scrollRestoreSectionIntoView(this.root, this.doc);
  }

  render() {
    const [live, body] = this.root?.children || [];
    if (!body) return;
    const active = this.root.contains(this.doc.activeElement) ? this.doc.activeElement.id : null;
    const open = [...body.querySelectorAll("details[open]")].map((item) => item.dataset.diffs);
    const record = this.record;
    this.shownState = this.hostState();
    const parts = this.result ? [`<div id="recovery-result" tabindex="-1">${recoveryResultHtml(this.result, this.tenantId())}</div>`] : [];
    if (this.job) parts.push(jobProgressHtml(this.job, { time: this.time }));
    else if (record) {
      parts.push(recoveryCardHtml(record, this.view(record.jobId), {
        others: this.pending.filter((item) => item !== record), busy: this.busy(), canReplan: this.canReplan(record),
        replanning: this.replanning(record), tenantId: this.tenantId(), time: this.time,
      }));
    } else if (this.unread) {
      parts.push('<div class="plan-execute-row"><span class="field-hint">중간에 멈춘 작업이 있는지 확인하지 못했습니다.</span><button type="button" class="button" data-recovery="reload">다시 확인</button></div>');
    }
    body.innerHTML = parts.join("");
    for (const item of body.querySelectorAll("details")) item.open = open.includes(item.dataset.diffs);
    if (active !== null) {
      (this.doc.getElementById(active || "-") || body.querySelector('[name="recovery-choice"]:checked') || body.querySelector("#recovery-title"))
        ?.focus({ preventScroll: true });
    }
    const view = record && !this.job ? this.view(record.jobId) : null;
    const spoken = !view?.choice || view.choice === "keep" ? ""
      : view.loading ? "지금 Azure 상태를 확인하고 있습니다."
        : view.review ? view.review.reason || `확인했습니다. 리소스 ${writes(view)}개가 바뀝니다.` : "";
    if (live.textContent !== spoken) live.textContent = spoken;
  }

  change(target) {
    const record = this.record;
    if (!record) return;
    const view = this.view(record.jobId);
    if (target.name === "recovery-choice") this.choose(record, target.value);
    if (target.id === "recovery-agree") { view.agreed = target.checked; this.render(); }
    if (target.dataset.recoveryOverwrite) {
      view.overwrite[target.checked ? "add" : "delete"](target.dataset.recoveryOverwrite);
      this.check(record);
    }
  }

  click(target) {
    const open = target.closest("[data-recovery-open]");
    if (open) { this.activeId = open.dataset.recoveryOpen; this.render(); this.focus(); return; }
    if (target.closest('[data-bundle="logs"]')) { this.onLogs(this.result); return; }
    const button = target.closest("[data-recovery]");
    if (!button || button.getAttribute("aria-disabled") === "true") return;
    const record = this.record, name = button.dataset.recovery;
    if (name === "reload") this.load();
    if (name === "retry") this.check(record);
    if (name === "detail") this.onDetail(record);
    if (name === "replan") this.replan(record);
    if (name === "reselect") { this.closeReplan(); this.render(); }
    if (name === "confirm") this.confirm(record);
  }

  choose(record, choice) {
    const view = this.view(record.jobId);
    Object.assign(view, { choice, review: null, loading: false, failed: false, agreed: false, turn: view.turn + 1 });
    view.overwrite.clear();
    if (choice === "keep") this.render(); else return this.check(record);
  }

  // Ask the server what the choice would change right now; a slower earlier answer is dropped.
  async check(record) {
    const view = this.view(record.jobId), turn = ++view.turn;
    Object.assign(view, { loading: true, failed: false, agreed: false });
    this.render();
    try {
      const review = await this.api.reviewRecovery({
        jobId: record.jobId, choice: view.choice,
        ...(view.overwrite.size ? { overwriteChanged: [...view.overwrite] } : {}),
      });
      if (turn === view.turn) view.review = review;
    } catch (error) {
      if (turn !== view.turn) return;
      Object.assign(view, { failed: true, review: null });
      this.onError(error);
    }
    if (turn !== view.turn) return;
    view.loading = false;
    this.render();
  }

  async confirm(record) {
    const view = this.view(record.jobId);
    if (blockedReason(record, view, this.busy())) return;
    view.loading = true;
    this.render();
    try {
      if (view.choice === "keep") {
        await this.api.keepRecovery(record.jobId);
        this.onKept(record);
        await this.load();
      } else await this.start(view.review.plan, { choice: view.choice, jobId: record.jobId });
    } catch (error) {
      this.onError(error);
    }
    view.loading = false;
    this.render();
  }
}
