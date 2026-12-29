// All data stays on this origin. No tokens or private profile fields are persisted.
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const state = {
  overview: null,
  schema: null,
  current: null,
  handoff: null,
  observed: new Map(),
  profileVersion: null,
  view: "opportunities",
  filter: "all",
  // Status honesty: when the shown data was read, and whether the latest read failed.
  lastRead: null,
  refreshError: null,
  // Overlapping reads settle in any order; the newest one to settle decides what is shown.
  refreshStarted: 0,
  refreshSettled: 0,
  // Signing out starts a new session; reads from an earlier one are dropped.
  session: 0,
  decisionsOpen: false,
};
const SESSION_ENDED =
  "Your session ended. Sign in again to continue; unsaved edits on this page were not kept.";
const DECISION_LIMIT = 6;
const OVERDUE_MS = 2 * 60 * 60 * 1000;
const WORKER_HEARTBEAT_WINDOW_MS = 5 * 60 * 1000;
let stripSignature = "[]";
const labels = (value) =>
  String(value || "unknown")
    .replaceAll("-", " ")
    .replaceAll("_", " ");
const json = (value) => JSON.stringify(value, null, 2);
const date = (value) =>
  value
    ? new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(value))
    : "Not confirmed";
const clock = (value) =>
  new Intl.DateTimeFormat(undefined, { timeStyle: "short" }).format(
    new Date(value),
  );
const validTime = (value) =>
  value != null && value !== "" && Number.isFinite(new Date(value).getTime());
function age(value) {
  const minutes = Math.floor((Date.now() - new Date(value).getTime()) / 60000);
  if (!(minutes >= 1)) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `${hours} h ago` : `${Math.floor(hours / 24)} d ago`;
}
// An age that keeps itself current. aria-live=off stops each tick being announced
// when the age sits inside a live region.
function ageNode(value) {
  const item = node("span", `(${age(value)})`, "age");
  item.dataset.since = value;
  item.setAttribute("aria-live", "off");
  return item;
}
const sentence = (text) => `${String(text).replace(/[.\s]+$/, "")}.`;
const number = (value) =>
  new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(
    Number(value || 0),
  );
function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}
function append(parent, ...children) {
  children.filter(Boolean).forEach((child) => parent.append(child));
  return parent;
}
function button(text, handler, className = "secondary") {
  const item = node("button", text, className);
  item.type = "button";
  item.addEventListener("click", () => run(handler));
  return item;
}
function badge(text, style = "") {
  return node("span", text, `badge ${style}`);
}
function showNotice(message, error = false) {
  const item = $("#notice");
  item.textContent = message;
  item.classList.toggle("error", error);
  item.hidden = false;
}
function message(error) {
  return typeof error === "string"
    ? error
    : error.message || "The request could not be completed.";
}
function parseJson(text, label) {
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(`${label} is not valid JSON.`);
  }
}
async function run(action) {
  try {
    await action();
  } catch (error) {
    // An ended session is explained on the sign-in screen; a failed refresh is
    // reported by the status strip and the topbar, not repeated in the notice.
    // A read from before a sign-out reports nothing: its page is gone.
    if (error.sessionEnded || error.dropped) return;
    if (!error.refreshFailure) showNotice(message(error), true);
    const dialog = $("dialog[open]");
    if (dialog) {
      let box = $(".dialog-error", dialog);
      if (!box) {
        box = node("p", "", "dialog-error error");
        box.setAttribute("role", "alert");
        dialog.prepend(box);
      }
      box.textContent = message(error);
    }
  }
}

async function api(path, { method = "GET", body, session = state.session } = {}) {
  const requestSession = session;
  let response;
  try {
    response = await fetch(path, {
      method,
      credentials: "same-origin",
      cache: "no-store",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    // The browser's own wording ("Failed to fetch") does not tell a person what happened.
    const error = new Error("The workspace server could not be reached");
    if (requestSession !== state.session) error.dropped = true;
    throw error;
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail
          .map((item) => `${(item.loc || []).join(".")}: ${item.msg}`)
          .join("; ")
      : data.detail;
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    // A response from an earlier session (for example, a slow pre-login 401 or a
    // stale request after re-login) must not sign out or mutate the current session.
    if (requestSession !== state.session) {
      error.dropped = true;
      throw error;
    }
    // Only a session that was in use has "ended"; a first visit or a rejected
    // token is not an ended session and must not advance the session counter.
    const sessionEnded = response.status === 401 && !$("#workspace").hidden;
    if (sessionEnded) {
      signedOut();
      $("#login-error").textContent = SESSION_ENDED;
    }
    error.sessionEnded = sessionEnded;
    throw error;
  }
  return data;
}
function signedOut() {
  state.session += 1;
  state.overview = null;
  state.current = null;
  state.handoff = null;
  state.observed.clear();
  state.profileVersion = null;
  state.lastRead = null;
  state.refreshError = null;
  state.decisionsOpen = false;
  $("#notice").hidden = true;
  renderStatus();
  $("#workspace").hidden = true;
  $("#login").hidden = false;
  $$("dialog[open]").forEach((item) => item.close());
  $("#detail").replaceChildren();
  $("#profile-json").value = "";
  $("#eligibility-form").reset();
  $("#interests-form").reset();
  $("#interests").replaceChildren();
  $("#search").value = "";
  state.filter = "all";
  // Keyboard users land on the field that continues, not on the page body.
  $("#access-token").focus();
}
const validVersion = (version) => Number.isSafeInteger(version) && version > 0;
function observeProfile(version) {
  if (
    validVersion(version) &&
    (state.profileVersion === null || version > state.profileVersion)
  )
    state.profileVersion = version;
}
function observeCandidates(records) {
  for (const record of records) {
    observeProfile(record.profile_version);
    const known = state.observed.get(record.id);
    // Delayed responses must not undo newer authority already observed here.
    if (
      known &&
      (record.version < known.version ||
        (record.version === known.version &&
          validVersion(record.profile_version) &&
          record.profile_version < known.profile_version))
    )
      continue;
    if (validVersion(record.version))
      state.observed.set(record.id, {
        id: record.id,
        state: record.state,
        version: record.version,
        profile_version: record.profile_version,
        prepared_profile_version: record.prepared_profile_version,
      });
  }
}
function handoffAuthorized(record) {
  if (
    !record ||
    record.state !== "awaiting-human" ||
    !validVersion(record.version)
  )
    return false;
  const known = state.observed.get(record.id),
    grant = state.handoff;
  const profile = grant?.profileVersion;
  return Boolean(
    grant &&
      grant.id === record.id &&
      grant.version === record.version &&
      validVersion(profile) &&
      grant.preparedProfileVersion === profile &&
      state.profileVersion === profile &&
      record.profile_version === profile &&
      record.prepared_profile_version === profile &&
      known?.state === "awaiting-human" &&
      known.version === record.version &&
      known.profile_version === profile &&
      known.prepared_profile_version === profile,
  );
}
function privateReviewAuthorized(record, review) {
  const known = state.observed.get(record.id),
    profile = review?.profile_version;
  return Boolean(
    state.current === record &&
      ["prepared", "awaiting-human"].includes(record.state) &&
      validVersion(record.version) &&
      review?.candidate_id === record.id &&
      review.candidate_version === record.version &&
      validVersion(profile) &&
      state.profileVersion === profile &&
      record.profile_version === profile &&
      record.prepared_profile_version === profile &&
      known?.state === record.state &&
      known.version === record.version &&
      known.profile_version === profile &&
      known.prepared_profile_version === profile,
  );
}
function reconcileHandoff() {
  $$(".private-review").forEach((item) => item.remove());
  if (!state.handoff || handoffAuthorized(state.observed.get(state.handoff.id)))
    return;
  state.handoff = null;
  $$("#detail-dialog a.external-link").forEach((link) => {
    const disabled = button("Review changed · reopen details", () => {});
    disabled.disabled = true;
    link.replaceWith(disabled);
  });
}
async function refresh() {
  $$(".private-review").forEach((item) => item.remove());
  const ticket = ++state.refreshStarted,
    session = state.session;
  let overview, schema;
  try {
    [overview, schema] = await Promise.all([
      api("/api/v1/overview", { session }),
      api("/api/v1/schema", { session }),
    ]);
  } catch (error) {
    if (session !== state.session) {
      // Signing out (or an ended session) left this read behind: report nothing.
      error.dropped = true;
    } else if (error.status !== 401 && !$("#workspace").hidden) {
      // Keep the rows on screen, but say plainly that they are not fresh. A newer
      // read that already settled makes this failure history, not state.
      error.refreshFailure = true;
      if (ticket > state.refreshSettled) {
        state.refreshSettled = ticket;
        state.refreshError = {
          message: message(error),
          at: Date.now(),
          attempts: (state.refreshError?.attempts || 0) + 1,
        };
        renderStatus();
      } else {
        error.dropped = true;
      }
    }
    throw error;
  }
  // A read still in flight when the person signed out must not reopen the workspace.
  if (session !== state.session) return;
  // Versions only move forward, so even a superseded read may withdraw a handoff.
  observeProfile(overview.profile?.version);
  observeCandidates(overview.candidates || []);
  reconcileHandoff();
  // An older read that settles after a newer one is stale: it must neither
  // replace newer rows nor clear a newer failure.
  if (ticket < state.refreshSettled) return;
  state.refreshSettled = ticket;
  state.lastRead = Date.now();
  state.refreshError = null;
  state.overview = overview;
  state.schema = schema;
  $("#login").hidden = true;
  $("#workspace").hidden = false;
  renderStatus();
  renderOverview();
  renderSources();
  renderProfile();
  renderReceipts(overview.receipts || []);
  if (state.view === "activity") await loadActivity();
}
// Status honesty. The topbar words when the data was read and what the worker is
// doing; the strip below it appears only while the data or the worker cannot be trusted.
function renderConnection() {
  const item = $("#connection");
  let text = "Private workspace";
  if (state.refreshError)
    text = state.lastRead
      ? `Refresh failed · showing data read ${clock(state.lastRead)}`
      : "Refresh failed";
  else if (state.lastRead)
    text = `Read ${clock(state.lastRead)} · ${age(state.lastRead)}`;
  if (item.textContent !== text) item.textContent = text;
  item.classList.toggle("warning-text", Boolean(state.refreshError));
}
function workerFresh(health) {
  if (!validTime(state.lastRead)) return false;
  const now = Date.now(),
    elapsed = now - state.lastRead;
  if (elapsed >= WORKER_HEARTBEAT_WINDOW_MS) return false;
  const heartbeat = health.worker?.updated_at;
  if (validTime(heartbeat)) {
    const heartbeatMs = new Date(heartbeat).getTime(),
      ageAtRead = state.lastRead - heartbeatMs;
    if (ageAtRead >= 0 && ageAtRead < WORKER_HEARTBEAT_WINDOW_MS)
      return now - heartbeatMs < WORKER_HEARTBEAT_WINDOW_MS;
  }
  return true;
}
function workerState(health) {
  if (
    !health ||
    typeof health !== "object" ||
    Array.isArray(health) ||
    typeof health.worker_healthy !== "boolean"
  )
    return { kind: "unknown" };
  if (health.worker_healthy) {
    const errors = health.worker?.detail?.errors;
    const count = Array.isArray(errors) ? errors.length : 0;
    if (!workerFresh(health))
      return { kind: "stale", checkedAt: state.lastRead, errors: count };
    return { kind: "running", errors: count };
  }
  if (health.worker == null) return { kind: "never" };
  if (typeof health.worker === "object")
    return { kind: "stopped", since: health.worker.updated_at };
  return { kind: "unknown" };
}
function renderWorker() {
  const item = $("#worker-status"),
    worker = workerState(state.overview?.health);
  item.hidden = !state.overview;
  let text = "",
    warningText = "",
    ok = false;
  if (worker.kind === "running") {
    text = "Worker running";
    if (worker.errors)
      warningText = ` · last cycle reported ${worker.errors} ${worker.errors === 1 ? "error" : "errors"}`;
    else ok = true;
  } else if (worker.kind === "stale") {
    const checked = validTime(worker.checkedAt)
      ? ` · last checked ${clock(worker.checkedAt)}`
      : "";
    const errs = worker.errors
      ? ` (${worker.errors} ${worker.errors === 1 ? "error" : "errors"})`
      : "";
    warningText = `Worker status unverified${checked}${errs}`;
  } else {
    const words = {
      stopped: "Worker not reporting",
      never: "Worker never reported",
      unknown: "Worker status unknown",
    };
    warningText = words[worker.kind];
  }
  const signature = `${text}|${warningText}|${ok}`;
  if (item.dataset.sig === signature) return;
  item.dataset.sig = signature;
  item.replaceChildren();
  item.classList.toggle("worker-ok", ok);
  if (text) item.append(text);
  if (warningText) item.append(node("span", warningText, "warning-text"));
}
function statusItems() {
  const items = [];
  if (state.refreshError) {
    const read = state.lastRead
      ? `The workspace below shows data read at ${clock(state.lastRead)} and may be out of date.`
      : "The workspace below may be out of date.";
    const attempt =
      state.refreshError.attempts > 1
        ? ` (attempt ${state.refreshError.attempts})`
        : "";
    items.push({
      key: "refresh",
      title: `Refresh failed at ${clock(state.refreshError.at)}${attempt}`,
      state: "Stale data",
      parts: [`${sentence(state.refreshError.message)} ${read}`],
      retry: true,
    });
  }
  const worker = workerState(state.overview?.health);
  if (worker.kind === "stopped")
    items.push({
      key: "worker",
      title: "Background worker not reporting",
      state: "Worker not reporting",
      parts: [
        ...(validTime(worker.since)
          ? [
              `No heartbeat since ${date(worker.since)} `,
              { since: worker.since },
              ". ",
            ]
          : ["No heartbeat time is recorded. "]),
        "Discovery polling and automatic expiry may be paused until it reports again. Recorded entries are unchanged.",
      ],
    });
  else if (worker.kind === "never")
    items.push({
      key: "worker",
      title: "Background worker has never reported",
      state: "Worker stopped",
      parts: [
        "No heartbeat is recorded. Discovery polling and automatic expiry do not run until it reports. Recorded entries are unchanged.",
      ],
    });
  else if (worker.kind === "unknown" && state.overview)
    items.push({
      key: "worker",
      title: "Worker status unknown",
      state: "Unknown",
      parts: ["The workspace did not report the background worker's health."],
    });
  return items;
}
function statusItem(item) {
  const text = node("p");
  item.parts.forEach((part) =>
    text.append(typeof part === "string" ? part : ageNode(part.since)),
  );
  const row = append(
    node("div", undefined, "status-item"),
    append(
      node("div", undefined, "status-head"),
      node("strong", item.title),
      badge(item.state, "warning"),
    ),
    text,
  );
  if (item.retry) {
    const retry = button("Retry refresh", refresh, "secondary");
    retry.dataset.key = item.key;
    row.append(retry);
  }
  return row;
}
function renderStrip() {
  const strip = $("#status-strip"),
    items = statusItems();
  // Rebuild only when something changed: a live region re-announces replaced content.
  const signature = JSON.stringify(items);
  if (signature === stripSignature) return;
  stripSignature = signature;
  const focused = strip.contains(document.activeElement)
    ? document.activeElement.dataset.key
    : null;
  strip.replaceChildren(...items.map(statusItem));
  strip.hidden = !items.length;
  if (focused) ($(`[data-key="${focused}"]`, strip) || $("#refresh")).focus();
}
function renderStatus() {
  renderConnection();
  renderWorker();
  renderStrip();
}
const overdue = (value) => Date.now() - new Date(value).getTime() > OVERDUE_MS;
// Only text changes on a tick: no request is made and no list is rebuilt.
function tickStatus() {
  renderConnection();
  renderWorker();
  $$("[data-since]").forEach((item) => {
    const text = `(${age(item.dataset.since)})`;
    if (item.textContent !== text) item.textContent = text;
  });
  $$("[data-overdue-since]").forEach((item) => {
    item.hidden = !overdue(item.dataset.overdueSince);
  });
}
setInterval(tickStatus, 30000);
async function mutate(path, body, method, confirmation, cid = null) {
  if (!window.confirm(confirmation)) return null;
  const result = await api(path, { method, body });
  showNotice("Saved.");
  await refresh();
  if (cid) await showDetail(cid);
  return result;
}
function valueText(candidate) {
  if (candidate.useful_value == null) return "Unassessed";
  if (candidate.currency) {
    try {
      return new Intl.NumberFormat(undefined, {
        style: "currency",
        currency: candidate.currency,
        maximumFractionDigits: 0,
      }).format(candidate.useful_value);
    } catch {
      return `${number(candidate.useful_value)} ${candidate.currency}`;
    }
  }
  return `${number(candidate.useful_value)} assessed`;
}
function metric(label, value, note) {
  return append(
    node("div", undefined, "metric"),
    node("p", label, "metric-label"),
    node("p", value, "metric-value"),
    node("p", note, "metric-note"),
  );
}
// OpenUI: one table renderer for every dense list, so rows stay compact and comparable.
function fillTable(host, columns, rows, emptyText) {
  host.replaceChildren();
  // emptyText null means the page owns its own empty state; show no second one here.
  if (!rows.length) {
    if (emptyText) host.append(node("p", emptyText, "table-empty"));
    return;
  }
  const table = node("table"),
    head = node("tr");
  columns.forEach((column) => head.append(node("th", column)));
  const thead = node("thead");
  thead.append(head);
  table.append(thead);
  const tbody = node("tbody");
  rows.forEach((cells) => {
    const row = node("tr");
    cells.forEach((cell) => {
      const td = node("td");
      if (cell && cell.nodeType) td.append(cell);
      else td.append(String(cell ?? ""));
      row.append(td);
    });
    tbody.append(row);
  });
  table.append(tbody);
  host.append(table);
}
function renderOverview() {
  const records = state.overview.candidates || [],
    metrics = state.overview.metrics || {};
  $("#nav-count").textContent = records.length;
  const profile = state.overview.profile;
  $("#eligibility-hint").hidden = Boolean(profile?.verified && profile.country && profile.age != null);
  const searches = (state.overview.sources || []).filter((s) =>
    s.enabled && s.approved && (s.kind === "ody-search" || s.poll?.result?.kind === "ody-search"));
  const latest = searches.length === 1 && searches[0].poll;
  const search = latest?.status === "succeeded" && latest.result;
  $("#metrics").replaceChildren(
    metric(
      "Tracked",
      number(metrics.total ?? records.length),
      search?.kind === "ody-search"
        ? `Last search · ${number(search.created)} new from ${number(search.examined)}`
        : "All stages, including history",
    ),
    metric(
      "Checks passed",
      number(
        records.filter(
          (r) =>
            !r.assessment.blocked &&
            ["discovered", "shortlisted"].includes(r.state),
        ).length,
      ),
      "Recorded eligibility checks passed",
    ),
    metric(
      "Confirmed",
      number(metrics.confirmed_entries),
      "Confirmed outcomes in your ledger",
    ),
    metric(
      "Prizes won",
      number(metrics.wins),
      `${number(metrics.minutes)} entry minutes recorded`,
    ),
  );
  const filter = $("#state-filter"),
    previous = filter.value;
  filter.replaceChildren(node("option", "All stages"));
  filter.firstChild.value = "";
  Object.keys(state.schema.transitions).forEach((stage) => {
    const option = node("option", labels(stage));
    option.value = stage;
    filter.append(option);
  });
  filter.value = previous;
  renderDecisions();
  renderCandidates();
}
const DECISION_GROUPS = [
  ["reconcile", (n) => `${n} to reconcile`],
  ["reserve", (n) => `${n} to reserve`],
  ["blocked", (n) => `${n} blocked`],
  ["receipt", (n) => `${n} ${n === 1 ? "receipt" : "receipts"} to verify`],
];
// "1 to reconcile · 4 to reserve": what the rows are, in the panel's own order.
function decisionComposition(rows, separator = " · ") {
  return DECISION_GROUPS.map(([group, phrase]) => [
    phrase,
    rows.filter((row) => row.group === group).length,
  ])
    .filter(([, count]) => count)
    .map(([phrase, count]) => phrase(count))
    .join(separator);
}
function focusDecisionItem(item) {
  if (!item || item.hidden) return false;
  const target = $("button", item) || item;
  if (target === item) item.tabIndex = -1;
  target.focus();
  return true;
}
function focusDecisionFallback(visibleItems, focusedIndex) {
  if (visibleItems.length) {
    const fallbackIndex = Math.min(
      Math.max(focusedIndex, 0),
      visibleItems.length - 1,
    );
    focusDecisionItem(visibleItems[fallbackIndex]);
    return;
  }
  const nearby = !$("#opportunities-view").hidden && $("#intake-open");
  (nearby || $("#refresh"))?.focus();
}
// OpenUI: the decision panel lists only items whose next move is yours, from recorded state.
function renderDecisions() {
  const panel = $("#decisions"),
    list = $("#decision-list"),
    more = $("#decision-more");
  const active = document.activeElement;
  const focusedItem =
    active && list.contains(active) ? active.closest("li") : null;
  const focusedKey = focusedItem?.dataset.decisionKey || null;
  const focusedIndex = focusedItem ? [...list.children].indexOf(focusedItem) : -1;
  const focusedMore = active === more;
  const records = state.overview?.candidates || [],
    receipts = state.overview?.receipts || [];
  const rows = [];
  records
    .filter((r) => r.state === "awaiting-human")
    .forEach((r) =>
      rows.push({
        key: `candidate:${r.id}`,
        group: "reconcile",
        record: r,
        action: "Reconcile outcome",
        note: "A handoff is reserved for this entry — record the outcome you saw.",
      }),
    );
  records
    .filter((r) => r.state === "prepared")
    .forEach((r) =>
      rows.push({
        key: `candidate:${r.id}`,
        group: "reserve",
        record: r,
        action: "Reserve handoff",
        note: "Private review is prepared — reserve before you enter.",
      }),
    );
  records
    .filter(
      (r) =>
        r.assessment?.blocked &&
        ["discovered", "shortlisted"].includes(r.state),
    )
    .forEach((r) =>
      rows.push({
        key: `candidate:${r.id}`,
        group: "blocked",
        record: r,
        action: "Review blockers",
        note: "Recorded blockers stop this entry being prepared.",
      }),
    );
  receipts.forEach((r) =>
    rows.push({
      key: `receipt:${r.id ?? `${r.candidate_id || ""}:${r.created_at || ""}:${r.subject || ""}`}`,
      group: "receipt",
      receipt: r,
      action: "Verify independently",
      note: `Untrusted ${r.kind} observation — a sender-domain match is not verification.`,
    }),
  );
  $("#decision-count").textContent = String(rows.length);
  panel.hidden = !rows.length;
  // A long list of identical discovery blockers should not push the ranked
  // opportunities below the fold. Reservations and receipts keep their places.
  const backlog = rows.length > DECISION_LIMIT && rows.every(
    (row) => row.group === "blocked" && row.record.state === "discovered",
  );
  const limit = backlog ? 0 : DECISION_LIMIT;
  panel.classList.toggle("research-only", backlog);
  more.dataset.firstHidden = limit;
  const overflow = rows.slice(limit);
  $("#decision-composition").textContent = decisionComposition(rows);
  more.hidden = !overflow.length;
  if (!overflow.length) state.decisionsOpen = false;
  more.setAttribute("aria-expanded", String(state.decisionsOpen));
  more.textContent = state.decisionsOpen
    ? "Show fewer"
    : backlog ? `Show all ${rows.length} blockers`
    : `Show ${overflow.length} more: ${decisionComposition(overflow, ", ")}`;
  list.replaceChildren();
  rows.forEach((row, index) => {
    const item = node("li"),
      body = node("div", undefined, "body");
    item.dataset.decisionKey = row.key;
    item.hidden = !state.decisionsOpen && index >= limit;
    if (row.record) {
      append(
        body,
        node("strong", row.record.candidate.title),
        node(
          "p",
          `${row.note} · ${labels(row.record.state)} · ${valueText(row.record.candidate)}`,
        ),
      );
      list.append(
        append(
          item,
          node("span", String(index + 1), "n"),
          body,
          button(
            `${row.action} ↗`,
            () => showDetail(row.record.id),
            "row-action",
          ),
        ),
      );
    } else {
      append(
        body,
        node("strong", row.receipt.subject || "Receipt observation"),
        node("p", `${row.note} · reported ${date(row.receipt.created_at)}`),
      );
      list.append(
        append(
          item,
          node("span", String(index + 1), "n"),
          body,
          row.receipt.candidate_id
            ? button(
                `${row.action} ↗`,
                () => showDetail(row.receipt.candidate_id),
                "row-action",
              )
            : node("span", "No linked entry", "row-action"),
        ),
      );
    }
  });
  if (focusedKey) {
    const items = [...list.children];
    const match = items.find(
      (item) => item.dataset.decisionKey === focusedKey && !item.hidden,
    );
    if (!focusDecisionItem(match)) {
      focusDecisionFallback(
        items.filter((item) => !item.hidden),
        focusedIndex,
      );
    }
  } else if (focusedMore) {
    if (!more.hidden) {
      more.focus();
    } else {
      const visible = [...list.children].filter((item) => !item.hidden);
      focusDecisionFallback(visible, visible.length - 1);
    }
  }
}
function stateBadge(record) {
  if (record.assessment.blocked) return "warning";
  if (record.state === "awaiting-human") return "state-awaiting";
  if (["won", "received", "rejected", "expired"].includes(record.state))
    return "state-closed";
  return "neutral";
}
function evidenceText(record) {
  return ({
    "rules-checked": "Rules checked",
    "rules-linked": "Rules linked · unchecked",
    "text-only": "Text only · unchecked",
    listing: "Listing only",
  })[record.ranking.evidence] || "Unchecked";
}
function limitText(c) {
  if (c.entry_limit == null) return "Limit unknown";
  const interval = ({
    single: "total",
    "rolling-24h": "every 24 hours",
    "calendar-day": "per day",
    weekly: "per week",
  })[c.entry_frequency];
  if (!interval) return "Limit unknown";
  return `${c.entry_limit} ${interval} per ${c.limit_scope || "unknown scope"}`;
}
function closingSoon(c, now) {
  const left = Date.parse(c.deadline) - now;
  return left > 0 && left <= 7 * 86400000;
}
function waitingReason(record, now) {
  if (record.state !== "confirmed") return "";
  if (record.candidate.entry_frequency === "single") return "Entry already recorded";
  const next = Date.parse(record.next_review_at);
  if (!Number.isFinite(next)) return "Reset time unknown";
  if (next >= Date.parse(record.candidate.deadline)) return "Closes before another review";
  return next > now ? `Check again ${date(record.next_review_at)}` : "";
}
function reviewGroups(records, now) {
  const active = records.filter(({ state, candidate: c, ranking, assessment }) =>
    !ranking.held_reason && assessment.eligibility !== "ineligible" &&
    (!c.deadline || Date.parse(c.deadline) > now) &&
    (["discovered", "shortlisted", "prepared"].includes(state) ||
      (state === "confirmed" && c.entry_limit && c.entry_frequency !== "single")),
  );
  const checked = (r) => r.ranking.evidence === "rules-checked";
  return {
    all: records,
    top: active.filter((r) => ["discovered", "shortlisted"].includes(r.state) && r.ranking.score > 0).slice(0, 5),
    closing: active.filter((r) => closingSoon(r.candidate, now))
      .sort((a, b) => Date.parse(a.candidate.deadline) - Date.parse(b.candidate.deadline)),
    daily: active.filter((r) => checked(r) && r.candidate.entry_limit &&
      ["calendar-day", "rolling-24h"].includes(r.candidate.entry_frequency)),
    checked: records.filter(checked),
    mail: records.filter((r) => r.assessment.rule_signals?.route?.includes("mail")),
  };
}
function renderCandidates() {
  const query = $("#search").value.trim().toLowerCase(),
    stage = $("#state-filter").value,
    all = state.overview?.candidates || [],
    now = Date.now();
  const matches = all.filter(({ state, candidate: c, ranking }) =>
    (!stage || stage === state) &&
    [c.title, c.sponsor, c.sponsor_domain, c.prize_description, ranking.category || c.category]
      .join(" ").toLowerCase().includes(query),
  );
  const groups = reviewGroups(matches, now);
  const records = groups[state.filter];
  $$(".review-filters button").forEach((control) => {
    const key = control.dataset.filter;
    control.setAttribute("aria-pressed", String(key === state.filter));
    if (!control.dataset.label) control.dataset.label = control.textContent;
    control.textContent = control.dataset.label;
    if (key !== "top") control.append(node("span", groups[key].length, "filter-count"));
  });
  const notes = {
    all: "Ranked by fit, effort, personal value and evidence.",
    top: "Check these leads first. Confirm the sponsor, free route and eligibility yourself.",
    closing: "Soonest first. Times are local and unchecked dates can change.",
    daily: "Checked rules with a daily or 24-hour limit. Confirm the reset before re-entering.",
    checked: "You marked these official rules checked. Other restrictions can still apply.",
    mail: "The source mentions mail. Check the address, handwriting and postmark requirements.",
  };
  $("#list-summary").textContent = `${records.length} shown · ${notes[state.filter]}`;
  $("#filter-reset").hidden = !(query || stage || state.filter !== "all");
  fillTable(
    $("#candidates"),
    [
      "Opportunity",
      "Priority",
      "Rules & limits",
      "Closes locally",
      "Stage",
      "Action",
    ],
    records.map((record) => {
      const c = record.candidate,
        title = node("div");
      append(
        title,
        node("strong", c.title),
        node("p", [c.sponsor || c.sponsor_domain || "Sponsor unknown",
          labels(record.ranking.category || c.category), valueText(c)].join(" · "), "small muted"),
      );
      const priority = append(node("div"), node("strong", `${number(record.ranking.score)} / 100`),
        node("p", record.ranking.held_reason || `${number(c.effort_minutes)} min estimate`, "small muted"));
      const rules = append(node("div"), node("span", evidenceText(record)),
        node("p", limitText(c), "small muted"));
      const wait = waitingReason(record, now);
      if (wait) rules.append(node("p", wait, "small due"));
      const closes = append(node("div"), node("span", date(c.deadline)));
      if (closingSoon(c, now)) closes.append(node("p", "Within 7 days", "small due"));
      else if (!c.deadline && validTime(c.observed_at))
        closes.append(node("p", `Seen ${age(c.observed_at)}`, "small muted"));
      return [
        title, priority, rules, closes,
        badge(labels(record.state), stateBadge(record)),
        button("Review ↗", () => showDetail(record.id), "row-action"),
      ];
    }),
    null,
  );
  $("#empty").hidden = Boolean(records.length);
  if (!records.length && all.length) {
    $("#empty h2").textContent = "No finds match this view.";
    $("#empty p").textContent =
      "Try another filter or reset to see all opportunities.";
    $("#empty-add").hidden = true;
  } else {
    $("#empty h2").textContent = "Your next find belongs here.";
    $("#empty p").textContent =
      "Add a giveaway URL or an approved discovery feed to begin reviewing opportunities.";
    $("#empty-add").hidden = false;
  }
}
function definition(items) {
  const dl = node("dl", undefined, "definition");
  items.forEach(([name, value]) =>
    append(dl, append(node("div"), node("dt", name), node("dd", value))),
  );
  return dl;
}
function listBlock(title, items) {
  const block = node("section", undefined, "detail-block");
  block.append(node("h3", title));
  const list = node("ul");
  (items.length ? items : ["None recorded"]).forEach((item) =>
    list.append(node("li", item)),
  );
  block.append(list);
  return block;
}
function safeLink(url, label, className = "") {
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol))
      return node("span", "Link unavailable");
    const link = node("a", label, className);
    link.href = parsed.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return node("span", "Link unavailable");
  }
}
async function showDetail(cid) {
  const record = await api(`/api/v1/candidates/${encodeURIComponent(cid)}`);
  state.current = record;
  observeCandidates([record]);
  reconcileHandoff();
  const c = record.candidate,
    root = $("#detail");
  root.replaceChildren();
  append(
    root,
    append(
      node("div", undefined, "dialog-head"),
      append(
        node("div"),
        node("p", c.sponsor || "SPONSOR UNVERIFIED", "eyebrow accent"),
        node("h2", c.title),
      ),
      button("×", () => $("#detail-dialog").close(), "icon-button"),
    ),
  );
  append(
    root,
    append(
      node("div", undefined, "detail-topline"),
      badge(labels(record.state), "neutral"),
      badge(
        "Eligibility " + record.assessment.eligibility,
        record.assessment.blocked ? "warning" : "",
      ),
      badge(`${labels(record.ranking.odds.tier)} odds`, "neutral"),
      badge(c.sponsor_verified ? "Sponsor checked" : "Sponsor unchecked", "neutral"),
      badge(evidenceText(record), "neutral"),
    ),
  );
  const columns = node("div", undefined, "detail-columns"),
    left = node("div"),
    right = node("div");
  append(
    left,
    node(
      "p",
      c.prize_description || "Prize description needs review.",
      "muted",
    ),
    definition([
      ["PERSONAL VALUE", valueText(c)],
      ["RETAIL VALUE", c.msrp == null ? "Unknown" :
        [number(c.msrp), c.currency || "(currency unknown)"].join(" ")],
      ["DEADLINE (YOUR LOCAL TIME)", date(c.deadline)],
      ["SPONSOR DOMAIN", c.sponsor_domain || "Unverified"],
      ["ENTRY LIMIT", [limitText(c), c.entry_timezone].filter(Boolean).join(" · ")],
    ]),
  );
  if (c.rules_url) left.append(safeLink(c.rules_url,
    c.rules_verified ? "Read official rules ↗" : "Check rules link ↗"));
  if (["discovered", "shortlisted"].includes(record.state))
    left.append(compareRules(record));
  if (c.rules_text) {
    if (c.entry_limit > 1) left.append(node("p", "The ledger supports one attempt per period, even when the rules allow more.", "small muted"));
    if (record.assessment.rule_signals) left.append(ruleSummary(record.assessment.rule_signals));
    if (c.rules_verified && c.rules_url && record.ranking.evidence === "rules-checked" &&
        record.assessment.rule_signals?.route?.includes("mail"))
      left.append(mailReference(record));
    if (c.rules_url && ["discovered", "shortlisted"].includes(record.state))
      left.append(checkFacts(record));
    else left.append(append(node("details"), node("summary", "View saved source text"),
        node("pre", c.rules_text, "rules-text")));
  }
  append(
    left,
    listBlock("Eligibility & review", record.assessment.reasons || []),
    listBlock("Evidence & privacy flags", record.assessment.flags || []),
    listBlock("Why this ranks here", record.ranking.why || []),
  );
  const odds = node("section", undefined, "detail-block");
  odds.append(node("h3", "Odds evidence"));
  const probability = record.ranking.odds.probability;
  odds.append(
    node(
      "p",
      probability == null
        ? "No numeric probability is supported by the recorded evidence."
        : `Recorded chance of at least one prize: ${number(probability * 100)}%. This depends on the recorded evidence and assumptions.`,
    ),
  );
  const evidence = node("details");
  append(
    evidence,
    node("summary", "Evidence, inputs & limitations"),
    node("pre", json(record.ranking.odds)),
  );
  append(left, odds, evidence);
  const handoff = node("section", undefined, "handoff");
  append(
    handoff,
    node("h3", "Your entry, your decision"),
    node(
      "p",
      "Review the official rules and facts, then prepare a private field review. Reserve a handoff before opening the entry page. You complete every challenge, consent and submission.",
    ),
  );
  const prepare = button(
    "1. Prepare entry review",
    () =>
      mutate(
        `/api/v1/candidates/${encodeURIComponent(cid)}/prepare`,
        { version: record.version },
        "POST",
        "Prepare this entry using the reviewed rules and your current verified profile? This does not enter the giveaway.",
        cid,
      ),
    "primary",
  );
  const wait = waitingReason(record, Date.now());
  if (wait) handoff.append(node("p", wait + ". Refresh before another review.", "small"));
  prepare.disabled = Boolean(wait) ||
    !["shortlisted", "confirmed"].includes(record.state) ||
    record.assessment.blocked;
  handoff.append(prepare);
  const reveal = button("Reveal permitted fields", async () => {
    const review = await api(
      `/api/v1/candidates/${encodeURIComponent(cid)}/review`,
    );
    if (
      state.current !== record ||
      !handoff.isConnected ||
      !$("#detail-dialog").open
    )
      return;
    observeProfile(review?.profile_version);
    const known = state.observed.get(cid);
    if (
      review?.candidate_id === cid &&
      validVersion(review.candidate_version) &&
      (!known || review.candidate_version > known.version)
    ) {
      // A newer reply disproves the captured record but does not supply its
      // current lifecycle/preparation state. Fresh details must establish that.
      observeCandidates([
        {
          id: cid,
          version: review.candidate_version,
          profile_version: review.profile_version,
        },
      ]);
    }
    reconcileHandoff();
    if (!privateReviewAuthorized(record, review))
      throw new Error(
        "This entry review changed. Reopen details and request a fresh private review.",
      );
    $(".private-review", handoff)?.remove();
    const privateBox = node("div", undefined, "private-review");
    append(
      privateBox,
      node(
        "p",
        "Private review · visible only on this screen until you close or refresh it.",
      ),
    );
    const fields = node("dl");
    Object.entries(review.fields || {}).forEach(([name, value]) =>
      append(fields, node("dt", labels(name)), node("dd", value)),
    );
    append(
      privateBox,
      fields,
      ...(review.warnings || []).map((warning) => node("p", warning)),
      button("Hide private fields", () => privateBox.remove(), "quiet"),
    );
    handoff.append(privateBox);
  });
  reveal.disabled = !["prepared", "awaiting-human"].includes(record.state);
  handoff.append(reveal);
  const reserve = button("2. Reserve human handoff", async () => {
    const reserved = await mutate(
      `/api/v1/candidates/${encodeURIComponent(cid)}/transition`,
      {
        version: record.version,
        state: "awaiting-human",
        confirmed: false,
        evidence: "",
      },
      "POST",
      "Reserve this entry for your manual submission? The reservation prevents another device from retrying an uncertain entry.",
    );
    if (reserved) {
      observeCandidates([reserved]);
      // The post-commit response is a fresh read and can describe a later
      // reservation owned by another device. Only our exact successor grants.
      const ownReservation =
        reserved.id === cid &&
        validVersion(record.version) &&
        validVersion(reserved.version) &&
        reserved.version === record.version + 1;
      state.handoff = ownReservation
        ? {
            id: cid,
            version: reserved.version,
            profileVersion: reserved.profile_version,
            preparedProfileVersion: reserved.prepared_profile_version,
          }
        : null;
      // mutate() refreshed before returning: newer authority may already have
      // invalidated this otherwise successful reservation response.
      if (!handoffAuthorized(reserved)) state.handoff = null;
      await showDetail(cid);
    }
  });
  reserve.disabled = record.state !== "prepared";
  handoff.append(reserve);
  if (handoffAuthorized(record)) {
    const entryLink = safeLink(
      c.url,
      "3. Open sponsor entry page ↗",
      "primary external-link",
    );
    entryLink.addEventListener("click", (event) => {
      if (!handoffAuthorized(record)) {
        event.preventDefault();
        return;
      }
      state.handoff = null;
      // Consume this page's navigation grant once. An uncertain browser outcome
      // requires reconciliation rather than another click on the entry link.
      setTimeout(() => {
        const used = button("Entry page opened · reconcile outcome", () => {});
        used.disabled = true;
        entryLink.replaceWith(used);
      }, 0);
    });
    handoff.append(entryLink);
  } else {
    const open = button("3. Open sponsor entry page ↗", () => {});
    open.disabled = true;
    handoff.append(open);
  }
  if (
    record.state === "awaiting-human" &&
    !(state.handoff?.id === cid && state.handoff.version === record.version)
  )
    handoff.append(
      node(
        "p",
        "This entry was already reserved. Reconcile its outcome on the originating device before any retry. Confirm that no submission occurred before releasing the reservation.",
        "small",
      ),
    );
  right.append(handoff);
  const transitions = state.schema.transitions[record.state] || [],
    outcomes = node("section", undefined, "detail-block");
  outcomes.append(node("h3", "Record your next step"));
  if (transitions.filter((stage) => stage !== "awaiting-human").length) {
    const form = node("form"),
      select = node("select"),
      selectLabel = node("label", "Next stage");
    selectLabel.append(select);
    transitions
      .filter((stage) => stage !== "awaiting-human")
      .forEach((stage) => {
        const option = node("option", labels(stage));
        option.value = stage;
        select.append(option);
      });
    const evidenceInput = node("textarea");
    evidenceInput.rows = 3;
    evidenceInput.maxLength = 2000;
    evidenceInput.placeholder =
      "What did you personally observe? Avoid sensitive personal data.";
    const evidenceLabel = node("label", "Observation / evidence");
    evidenceLabel.append(evidenceInput);
    const minutes = node("input");
    minutes.type = "number";
    minutes.min = "0";
    minutes.max = "1440";
    minutes.step = "0.5";
    minutes.value = "0";
    const minutesLabel = node("label", "Time spent (minutes)");
    minutesLabel.append(minutes);
    const confirm = node("input");
    confirm.type = "checkbox";
    const confirmLabel = node("label", undefined, "check");
    append(
      confirmLabel,
      confirm,
      node(
        "span",
        "I personally verified this observation. A receipt or sender-domain match alone is not verification.",
      ),
    );
    const save = node("button", "Record stage change", "secondary");
    save.type = "submit";
    append(form, selectLabel, evidenceLabel, minutesLabel, confirmLabel, save);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      run(async () => {
        const observed =
          [
            "submitted-unconfirmed",
            "confirmed",
            "won",
            "claim-pending",
            "received",
          ].includes(select.value) ||
          (record.state === "awaiting-human" && select.value === "shortlisted");
        if (observed && (!confirm.checked || !evidenceInput.value.trim()))
          throw new Error(
            "This observation requires evidence and your explicit verification.",
          );
        await mutate(
          `/api/v1/candidates/${encodeURIComponent(cid)}/transition`,
          {
            state: select.value,
            version: record.version,
            evidence: evidenceInput.value.trim(),
            confirmed: confirm.checked,
            minutes: Number(minutes.value),
          },
          "POST",
          `Record this opportunity as “${labels(select.value)}”? This updates the shared entry ledger.`,
          cid,
        );
      });
    });
    outcomes.append(form);
  } else outcomes.append(node("p", "No further stage changes are available."));
  right.append(outcomes);
  append(columns, left, right);
  root.append(columns);
  const edit = node("details");
  append(
    edit,
    node("summary", "Review or edit structured facts"),
    node(
      "p",
      "Saving facts invalidates the prepared review. Verify all extracted facts against the sponsor and official rules.",
      "small muted",
    ),
  );
  const editForm = node("form"),
    editor = node("textarea", undefined, "json-editor");
  editor.rows = 20;
  editor.spellcheck = false;
  editor.value = json(c);
  editor.setAttribute("aria-label", "Candidate facts JSON");
  const saveFacts = node("button", "Save reviewed facts", "secondary");
  saveFacts.type = "submit";
  saveFacts.disabled = ![
    "discovered",
    "shortlisted",
    "prepared",
    "rejected",
  ].includes(record.state);
  append(editForm, editor, saveFacts);
  editForm.addEventListener("submit", (event) => {
    event.preventDefault();
    run(() =>
      mutate(
        `/api/v1/candidates/${encodeURIComponent(cid)}`,
        {
          candidate: parseJson(editor.value, "Candidate facts JSON"),
          version: record.version,
        },
        "PATCH",
        "Save these facts and invalidate any previously prepared review?",
        cid,
      ),
    );
  });
  edit.append(editForm);
  root.append(edit);
  const history = node("details");
  append(
    history,
    node("summary", "Entry history & observations"),
    node(
      "pre",
      json({
        submissions: record.submissions || [],
        events: record.events || [],
      }),
    ),
  );
  root.append(history);
  if (!$("#detail-dialog").open) $("#detail-dialog").showModal();
}

// The approval-aware poll projection, never the legacy columns: those can carry a previous approval's outcome.
function pollCell(source) {
  const poll = source.poll && typeof source.poll === "object" ? source.poll : {};
  const latest = [poll.completed_at, poll.started_at].find(validTime);
  const cell = node("div", undefined, "poll-cell"),
    detail = node("span");
  const stamp = (value, prefix = "") => {
    if (validTime(value)) detail.append(` · ${prefix}${date(value)} `, ageNode(value));
  };
  // A started poll with no result is not a success, and an unrecorded outcome is not "never".
  if (poll.status === "succeeded") {
    cell.append(badge("Succeeded"));
    stamp(poll.completed_at);
  } else if (poll.status === "failed") {
    cell.append(badge("Failed", "warning"));
    stamp(latest);
    if (poll.error_type) detail.append(` · ${poll.error_type}`);
  } else if (poll.status === "started") {
    cell.append(badge("No result", "warning"));
    stamp(poll.started_at, "started ");
  } else if (poll.status === "never-polled") {
    cell.append(badge("Never polled", "neutral"));
  } else {
    cell.append(badge("Unknown", "neutral"));
    detail.append(" · no validated poll outcome is recorded");
  }
  cell.append(detail);
  if (source.enabled && source.approved && latest) {
    const flag = badge("Overdue", "warning");
    flag.dataset.overdueSince = latest;
    flag.hidden = !overdue(latest);
    cell.append(" ", flag);
  }
  if (poll.status === "succeeded" && poll.result) {
    const result = poll.result;
    const counts = [];
    if (Number.isInteger(result.examined)) counts.push(`${result.examined} examined`);
    if (result.kind === "ody-search") {
      counts.push(`${result.created} new`, `${result.duplicate_held} already tracked`);
      const skipped = Object.values(result.skipped).reduce((a, b) => a + b, 0);
      counts.push(`${skipped} filtered`);
      if (result.ambiguous) counts.push(`${result.ambiguous} ambiguous`);
      if (result.skipped_cap) counts.push(`${result.skipped_cap} over limit`);
    } else if (Number.isInteger(result.admitted)) {
      counts.push(`${result.admitted} admitted`);
    }
    if (counts.length) cell.append(node("p", counts.join(" · "), "small muted"));
  }
  return cell;
}

function renderSources() {
  const sources = state.overview.sources || [];
  fillTable(
    $("#sources"),
    ["Source", "State", "Last poll", "Access policy review", "Action"],
    sources.map((source) => [
      (() => {
        const cell = node("div");
        append(
          cell,
          node("strong", source.name),
          node("p", source.url, "small muted"),
        );
        return cell;
      })(),
      badge(
        source.enabled ? "Enabled" : "Paused",
        source.enabled ? "" : "warning",
      ),
      pollCell(source),
      source.policy_notes || "No notes recorded",
      (() => {
        const cell = node("div", undefined, "row-actions");
        cell.append(
          button(
            source.enabled ? "Pause" : "Enable",
            () =>
              mutate(
                `/api/v1/sources/${encodeURIComponent(source.id)}/enabled`,
                { enabled: !source.enabled },
                "PUT",
                `${source.enabled ? "Pause" : "Enable"} this approved discovery source?`,
              ),
            "row-action",
          ),
          button(
            "Poll now",
            () =>
              mutate(
                `/api/v1/sources/${encodeURIComponent(source.id)}/poll`,
                {},
                "POST",
                "Poll this approved feed now under its access policy? Discovered opportunities remain unverified.",
              ),
            "row-action",
          ),
        );
        return cell;
      })(),
    ]),
    "No approved discovery feeds yet. Add a feed above to start a deliberate discovery loop.",
  );
}
function renderProfile() {
  const profile = { ...state.overview.profile };
  $("#country").value = profile.country ?? "";
  $("#region").value = profile.region ?? "";
  $("#age").value = profile.age ?? "";
  $("#eligibility-verified").checked = profile.verified === true;
  renderInterests(profile);
  delete profile.version;
  delete profile.available_fields;
  profile.fields = {};
  $("#profile-json").value = json(profile);
  $("#available-fields").textContent =
    `Stored private field names: ${(state.overview.profile.available_fields || []).join(", ") || "None"}. Values remain redacted.`;
}
function renderReceipts(receipts) {
  fillTable(
    $("#receipts"),
    ["Observation", "Subject", "Sender domain", "Reported", "Action"],
    receipts.map((receipt) => [
      badge("Untrusted", "warning"),
      receipt.subject || labels(receipt.kind),
      receipt.sender_domain || "Unknown",
      date(receipt.created_at),
      receipt.candidate_id
        ? button(
            "Review matching entry ↗",
            () => showDetail(receipt.candidate_id),
            "row-action",
          )
        : "No linked entry",
    ]),
    "No receipt observations recorded.",
  );
}
async function loadActivity() {
  const events = await api("/api/v1/events");
  fillTable(
    $("#events"),
    ["Time", "Recorded", "Details"],
    events.map((event) => [
      date(event.created_at),
      labels(event.kind),
      (() => {
        const detail = node("details");
        append(
          detail,
          node("summary", "View details"),
          node("pre", json(event.detail)),
        );
        return detail;
      })(),
    ]),
    "Your workspace activity will appear here.",
  );
}
async function switchView(name) {
  state.view = name;
  $$(".view").forEach((view) => (view.hidden = view.id !== `${name}-view`));
  $$(".nav-button").forEach((item) => {
    item.classList.toggle("active", item.dataset.view === name);
    if (item.dataset.view === name) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  if (name === "activity") await loadActivity();
}

$("#login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const input = $("#access-token");
    try {
      await api("/session", { method: "POST", body: { token: input.value } });
      state.session += 1;
      state.refreshSettled = state.refreshStarted;
      input.value = "";
      $("#login-error").textContent = "";
      await refresh();
    } catch (error) {
      if (error.dropped) return;
      input.value = "";
      $("#login-error").textContent = message(error);
    }
  });
});
$("#logout").addEventListener("click", () =>
  run(async () => {
    if (!window.confirm("Sign out of this private workspace?")) return;
    await api("/session", { method: "DELETE", body: {} });
    signedOut();
  }),
);
$("#refresh").addEventListener("click", () => run(refresh));
$$(".nav-button").forEach((item) =>
  item.addEventListener("click", () =>
    run(() => switchView(item.dataset.view)),
  ),
);
$("#search").addEventListener("input", renderCandidates);
$("#state-filter").addEventListener("change", renderCandidates);
$$(".review-filters button").forEach((control) => control.addEventListener("click", () => {
  state.filter = control.dataset.filter;
  renderCandidates();
}));
$("#edit-eligibility").addEventListener("click", () => run(async () => {
  await switchView("profile");
  $("#country").focus();
}));
$("#filter-reset").addEventListener("click", () => {
  $("#search").value = "";
  $("#state-filter").value = "";
  state.filter = "all";
  renderCandidates();
  $("#search").focus();
});
function openIntake() {
  $("#intake-dialog").showModal();
}
$("#intake-open").addEventListener("click", openIntake);
$("#empty-add").addEventListener("click", openIntake);
$$(".close-dialog").forEach((item) =>
  item.addEventListener("click", () => item.closest("dialog").close()),
);
$("#detail-dialog").addEventListener("close", () => {
  $("#detail").replaceChildren();
  state.current = null;
});
$("#intake-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const raw = $("#intake-json").value.trim(),
      url = $("#intake-url").value.trim(),
      text = $("#intake-text").value;
    if (!raw && !url)
      throw new Error("Supply a giveaway URL or structured candidate JSON.");
    const body = raw
      ? { candidate: parseJson(raw, "Candidate JSON") }
      : { url, ...(text.trim() ? { text } : {}) };
    const result = await mutate(
      "/api/v1/candidates",
      body,
      "POST",
      "Add this opportunity as an unverified discovery for review?",
    );
    if (result) {
      $("#intake-dialog").close();
      $("#intake-form").reset();
      await showDetail(result.id);
    }
  });
});
$("#source-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const data = new FormData(event.target);
    const result = await mutate(
      "/api/v1/sources",
      {
        name: data.get("name"),
        url: data.get("url"),
        policy_notes: data.get("policy_notes"),
        approved: data.get("approved") === "on",
      },
      "POST",
      "Add this source and authorize polling under the access policy you reviewed?",
    );
    if (result) event.target.reset();
  });
});
$("#interests-form").addEventListener("submit", saveInterests);
$("#eligibility-form").addEventListener("input", (event) => {
  if (event.target.id !== "eligibility-verified") $("#eligibility-verified").checked = false;
});
$("#eligibility-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const profile = {
    country: $("#country").value.trim().toUpperCase(),
    region: $("#region").value.trim() || null,
    age: $("#age").valueAsNumber,
    verified: $("#eligibility-verified").checked,
  };
  run(() => mutate("/api/v1/profile", { profile, version: state.overview.profile.version }, "PUT",
    "Save these eligibility details? This invalidates any prepared entry reviews."));
});
$("#profile-form").addEventListener("submit", (event) => {
  event.preventDefault();
  run(() =>
    mutate(
      "/api/v1/profile",
      { profile: parseJson($("#profile-json").value, "Profile JSON"), version: state.overview.profile.version },
      "PUT",
      "Save this profile? Changes invalidate prepared reviews. Verify that your eligibility facts are accurate.",
    ),
  );
});
$("#decision-more").addEventListener("click", () => {
  state.decisionsOpen = !state.decisionsOpen;
  renderDecisions();
  if (!state.decisionsOpen) return;
  // Move focus into what was revealed: its action, or the row itself when it has none.
  focusDecisionItem($$("#decision-list > li")[Number($("#decision-more").dataset.firstHidden)]);
});
refresh().catch((error) => {
  // A first visit has no session; any other failure must not leave a blank sign-in screen.
  if (error.dropped || error.status === 401 || !$("#workspace").hidden) return;
  $("#login-error").textContent =
    `The workspace could not be loaded: ${sentence(message(error))} Sign in again to retry.`;
});
