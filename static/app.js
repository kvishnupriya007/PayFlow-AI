"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const money = (n) => "₹" + Number(n || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
const plural = (n, word) => `${n} ${n === 1 ? word : /[^aeiou]y$/.test(word) ? word.slice(0, -1) + "ies" : word + "s"}`;
const niceDate = (iso) => new Date(iso + "T00:00").toLocaleDateString("en-IN", { day: "numeric", month: "short" });
let state = null;
let openDraft = null;
let curve = null;
let curveStep = 4;

async function request(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  const token = sessionStorage.getItem("payflow-token");
  if (token) headers["X-Access-Token"] = token;
  if (options.json) { headers["Content-Type"] = "application/json"; options.body = JSON.stringify(options.json); }
  let res;
  try { res = await fetch(url, { ...options, headers }); }
  catch { throw new Error("PayFlow isn't responding. Check that the server is still running, then try again."); }
  if (res.status === 401) {
    const body = await res.clone().json().catch(() => ({}));
    if (body.sign_in) { location.href = "/login"; throw new Error("Sign in to continue."); }
    askForToken();
  }
  if (!res.ok) {
    const body = await res.clone().json().catch(() => ({}));
    const err = new Error(typeof body.detail === "string" ? body.detail : "Some details need fixing. Check the email, amount and date.");
    err.field = body.field; err.status = res.status; throw err;
  }
  return res;
}
const get = async (url) => (await request(url)).json();
const post = async (url, json) => (await request(url, { method: "POST", json: json || {} })).json();

let toastTimer;
function toast(text, undo) {
  $("toast").textContent = text;
  if (undo) {
    const b = document.createElement("button"); b.className = "toast-undo"; b.textContent = "Undo";
    b.onclick = async () => { $("toast").classList.remove("show"); try { await undo(); } catch (err) { toast(err.message); } };
    $("toast").append(" ", b);
  }
  $("toast").classList.toggle("has-action", Boolean(undo));
  $("toast").classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").classList.remove("show"), 5000);
}

async function refresh() { state = await get("/api/state"); render(); }

const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
const pause = (ms) => new Promise((done) => setTimeout(done, calm ? 0 : ms));
const plain = (text) => String(text).replace(/[*#_`]/g, "");

function render() {
  const { config, plan } = state;
  const live = config.memory_mode === "hindsight-cloud";
  $("memoryStatus").className = "dot" + (live ? " live" : "");
  $("memoryStatus").textContent = live ? "Hindsight Cloud" : config.hindsight_key_configured ? "Hindsight reconnecting" : "Local memory";
  $("memoryStatus").title = config.memory_problem ? `${config.memory_problem}. PayFlow keeps working from its local copy and syncs when Hindsight is back.` : live ? "Connected to Hindsight Cloud" : "";
  $("headline").textContent = plan ? plan.headline : "Who needs a reminder today?";
  $("advice").textContent = plan ? plain(plan.advice.text) : "The agent reads new replies, recalls how each client behaves, decides who to contact, and writes the emails for you to approve.";
  $("teamsButton").hidden = !(plan && config.teams_configured);
  $("planTitle").hidden = !plan;
  document.querySelectorAll("[data-stage]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.stage === config.stage));
  // a real account works on its own invoices: the sample switch and "clear sample data" belong to sample workspaces only
  const ownData = config.stage === "own";
  document.querySelectorAll("[data-stage]").forEach((b) => { (b.closest("[role=group]") || b).hidden = ownData; });
  document.querySelectorAll("[data-act=own-data]").forEach((b) => { (b.closest(".foot") || b).hidden = ownData; });
  const names = state.invoices.filter((r) => r.payment_status !== "Paid").map((r) => r.client_name);
  const chips = document.querySelectorAll(".ask .chips [data-act=ask]");
  if (chips.length === 3 && ownData) {
    chips[1].textContent = names[0] ? `What do you know about ${names[0]}?` : "How does PayFlow decide who to remind?";
    chips[2].textContent = names[1] ? `${names[1]} replied: we'll pay on Friday` : names[0] ? `${names[0]} replied: we'll pay on Friday` : "What should I set up first?";
  }
  const waiting = state.messages.filter((m) => m.status !== "done").length;
  $("inboxCount").textContent = waiting; $("inboxCount").hidden = !waiting;
  if (!working) renderDesk();
  renderSummary(); renderCash(); renderPlan(); renderInbox(); renderInvoices(); renderMemory(); renderPicker(); renderConnect();
}

/* ---------- the agent's desk ---------- */
let working = false;
const blockedFor = (name) => state.messages.some((m) => m.client_name === name && m.status === "blocked");
// what a new owner does first, ticked off as they go
function startSteps() {
  const c = state.config, has = state.invoices.length > 0, upi = Boolean(c.owner_upi_id), model = c.models.some((m) => m.ready);
  const step = (done, title, text, act) => `<li class="${done ? "done" : ""}"><span class="tick" aria-hidden="true">${done ? "✓" : ""}</span><div><b>${title}</b><p>${text}</p></div>${done ? `<span class="soft">Done</span>` : act}</li>`;
  return `<div class="start"><p>${has ? "Every invoice is paid. Nothing to chase today." : "Three steps and the agent can start working for you."}</p>${has ? "" : `<ol class="steps">
    ${step(upi, "Add your UPI ID", "Clients pay you straight from the payment link in each reminder.", `<button data-act="go-connect">Add UPI ID</button>`)}
    ${step(has, "Add your invoices", "Type them in, or import the Excel or CSV sheet you already keep.", `<span class="pair-acts"><button class="primary" data-act="add-invoice">Add invoice</button><button data-act="import">Import</button></span>`)}
    ${step(model, "Connect an AI model", "Optional. Without one, a built-in writer drafts the emails.", `<button data-act="go-connect">Connect</button>`)}
  </ol>`}</div>`;
}
function renderDesk() {
  const open = state.invoices.filter((r) => r.payment_status !== "Paid");
  const decided = new Map((state.plan ? state.plan.items : []).map((i) => [i.client_name, i]));
  $("papers").innerHTML = open.slice(0, 16).map((r) => {
    const d = decided.get(r.client_name);
    return `<button class="paper${d ? " turned" : ""}" data-act="open-item" data-id="${esc(r.invoice_id)}" data-client="${esc(r.client_name)}">
      <span class="face"><strong>${esc(r.client_name)}</strong><span class="amt">${money(r.amount)}</span><small class="seen">${lastSeen(r)}</small><span class="tag ${priority(r)[0]}">${priority(r)[1]}</span></span>
      <span class="face back ${d ? d.action : ""}"><strong>${esc(r.client_name)}</strong><span class="amt">${money(r.amount)}</span><em>${d ? esc(d.title) : ""}</em>${d && blockedFor(r.client_name) ? `<span class="shield">Fake blocked</span>` : ""}</span></button>`;
  }).join("") || startSteps();
  if (!state.plan) { $("liveLine").textContent = open.length ? `${plural(open.length, "open invoice")} and ${plural(state.messages.filter((m) => m.status === "new").length, "new reply")} on the desk.` : "The desk is clear."; $("logBox").hidden = true; }
  else if (!$("log").children.length) $("liveLine").textContent = "Select a client to see the decision and the email.";
}
function priority(r) {
  if (r.broken_promises || r.days_overdue >= 10) return ["high", "High priority"];
  if (r.days_overdue > 0) return ["watch", `${plural(r.days_overdue, "day")} late`];
  return ["calm", "Not due yet"];
}
const lastSeen = (r) => /^\d{4}-\d{2}-\d{2}/.test(r.last_contacted || "") ? `Last contacted ${niceDate(r.last_contacted.slice(0, 10))}` : "Not contacted yet";
const paperOf = (name) => document.querySelector(`.paper[data-client="${CSS.escape(name || "")}"]`);
const STEP_NAMES = { read: "Read", promise: "Noticed", recall: "Recalled", decide: "Decided", write: "Wrote", done: "Finished", error: "Stopped" };
const STEP_TIME = { read: 520, promise: 420, recall: 110, decide: 300, write: 320 };

/* Shows each step the server reports. The steps are real; only the pace is slowed so you can follow. */
async function runLive() {
  working = true; openDraft = null;
  const locked = document.querySelectorAll('[data-act="run-round"], [data-act="stage"]');
  locked.forEach((b) => { b.disabled = true; });
  const plan = state.plan; state.plan = null; renderDesk(); state.plan = plan;
  $("log").textContent = ""; $("logBox").hidden = false; $("cash").hidden = true; $("plan").textContent = ""; $("planTitle").hidden = true;
  $("headline").textContent = "Working through today's invoices"; $("advice").textContent = "";
  try {
    const res = await request("/api/round/live", { method: "POST" });
    const reader = res.body.getReader(), decode = new TextDecoder();
    let rest = "";
    for (;;) {
      const { done, value } = await reader.read();
      rest += value ? decode.decode(value, { stream: true }) : "";
      const lines = rest.split("\n"); rest = lines.pop();
      for (const line of lines) if (line) await showStep(JSON.parse(line));
      if (done) break;
    }
  } finally { working = false; locked.forEach((b) => { b.disabled = false; }); document.querySelectorAll(".paper.active").forEach((p) => p.classList.remove("active")); }
}
async function showStep(e) {
  document.querySelectorAll(".paper.active").forEach((p) => p.classList.remove("active"));
  const p = paperOf(e.client), li = document.createElement("li");
  li.innerHTML = `<b>${STEP_NAMES[e.step] || esc(e.step)}</b><span>${esc(e.text)}</span>`;
  if (e.state === "blocked") li.className = "blocked";
  $("log").append(li); $("log").scrollTop = $("log").scrollHeight;
  $("liveLine").textContent = e.step === "done" ? "Done. Select a client to see the decision and the email." : e.text;
  if (p) {
    if (e.step !== "recall") p.classList.add("active");
    if (e.step === "recall") p.querySelectorAll("i").forEach((line, n) => { if (n < parseInt(e.text, 10)) line.classList.add("got"); });
    if (e.state === "blocked") p.querySelectorAll(".face").forEach((f) => f.insertAdjacentHTML("beforeend", `<span class="shield">Fake blocked</span>`));
    if (e.step === "decide") { const b = p.querySelector(".back"); b.classList.add(e.state); b.querySelector("em").textContent = e.text.split(". ")[0]; p.classList.add("turned"); }
  }
  if (e.step === "error") toast(e.text);
  await pause(STEP_TIME[e.step] || 0);
}

/* ---------- expected cash ---------- */
function renderSummary() {
  const s = state.stats, open = state.invoices.filter((r) => r.payment_status !== "Paid");
  $("summaryFigures").innerHTML = [
    ["Outstanding", money(s.total_outstanding), plural(s.unpaid_count, "open invoice")],
    ["Overdue", money(s.overdue_amount), plural(s.overdue_count, "invoice")],
    ["Collected", money(s.collected_amount), plural(s.paid_count, "paid invoice")],
    ["Remembered", String(state.memories.length), "facts about clients and you"],
  ].map(([k, v, note]) => `<div><dt>${k}</dt><dd>${v}<small>${note}</small></dd></div>`).join("");
  const top = Math.max(1, ...open.map((r) => r.amount));
  $("summaryBars").innerHTML = open.slice(0, 9).map((r) => `<i class="${r.days_overdue > 0 ? "late" : ""}" data-h="${Math.round(18 + 82 * r.amount / top)}" title="${esc(r.client_name)}, ${money(r.amount)}"></i>`).join("");
  $("summaryBars").querySelectorAll("i").forEach((b) => { b.style.height = b.dataset.h + "%"; });
}

function renderCash() {
  const box = $("cash"), cash = state.plan && state.plan.cash;
  box.hidden = !cash || !cash.rows.length || working;
  if (box.hidden) return;
  const start = new Date(state.plan.date + "T00:00"), top = Math.max(...cash.rows.map((r) => r.amount));
  const days = Array.from({ length: 10 }, (_, n) => { const d = new Date(start); d.setDate(d.getDate() + n + 1); return d; });
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const short = (n) => n >= 100000 ? `₹${(n / 100000).toFixed(2).replace(/\.?0+$/, "")}L` : `₹${Math.round(n / 1000)}k`;
  const none = cash.rows.filter((r) => !r.date || r.date > iso(days[9]));
  box.innerHTML = `<div class="cash-top"><div><h2 id="cashTitle">Expected cash, based on how each client behaves</h2><p>${cash.totals.likely ? `${money(cash.totals.likely)} likely by ${esc(cash.likely_by)}` : "Not enough history for a forecast yet"}</p></div>
    <div class="key"><span>Likely</span><span class="maybe">Maybe</span></div></div>
    <div class="days">${days.map((d) => `<div class="day${d.getDay() % 6 ? "" : " weekend"}">${cash.rows.filter((r) => r.date === iso(d)).map((r) => `<button class="pay ${r.chance}" data-act="why-cash" data-id="${esc(r.invoice_id)}" data-h="${Math.round(44 + 70 * r.amount / top)}" title="${esc(r.why)}">${esc(r.client_name.split(" ")[0])}<br>${short(r.amount)}</button>`).join("")}<span>${d.toLocaleDateString("en-IN", { weekday: "short" })}<br>${d.getDate()}</span></div>`).join("")}</div>
    ${none.length ? `<ul>${none.map((r) => `<li>${r.chance === "at risk" ? "<b>At risk</b>" : r.date ? "Later" : "No date yet"}: ${esc(r.client_name)}, ${money(r.amount)}. ${esc(r.why)}</li>`).join("")}</ul>` : ""}`;
  box.querySelectorAll("[data-h]").forEach((b) => { b.style.height = b.dataset.h + "px"; });
}

/* ---------- replies ---------- */
let openMessage = null;
const STATES = { new: "New", done: "Safe", blocked: "Blocked", check: "Needs a look" };
const flagged = (text, signals) => {
  let html = esc(text);
  for (const s of signals) { const q = esc(s.quote || ""); if (q && s.level !== "good" && html.includes(q)) html = html.replace(q, `<mark>${q}</mark>`); }
  return html;
};
function renderInbox() {
  const list = state.messages;
  if (!list.some((m) => m.id === openMessage)) openMessage = (list.find((m) => m.status === "blocked") || list[0] || {}).id;
  $("threads").innerHTML = list.map((m) => `<button data-act="open-message" data-id="${m.id}" ${m.id === openMessage ? 'aria-current="true"' : ""}><span class="from"><b>${esc(m.client_name)}</b><span class="state ${m.status}">${STATES[m.status]}</span></span><p>${esc(m.body)}</p></button>`).join("") || `<p class="empty">No replies yet.</p>`;
  const m = list.find((x) => x.id === openMessage);
  if (!m) { $("message").innerHTML = `<h2>Nothing to read</h2><p class="muted">When a client replies, paste it with Check a reply. The agent looks for signs of fraud, then learns from it.</p>`; return; }
  const banner = m.status === "new" ? "Not read yet. The agent reads it in the next round." : m.outcome;
  const held = m.status === "blocked" || m.status === "check";
  $("message").innerHTML = `<h2>${held && m.status === "blocked" ? "Someone claiming to be " : ""}${esc(m.client_name)}</h2><p class="addr">${flagged(m.sender || "Pasted reply", m.signals)}, about ${esc(m.invoice_id)}</p>
    <div class="banner ${m.status}">${esc(banner)}</div><div class="quote">${flagged(m.body, m.signals)}</div>
    ${m.signals.length ? `<ul class="signals">${m.signals.map((s) => `<li class="${s.level}"><b>${esc(s.label)}</b><span>${esc(s.detail)}</span></li>`).join("")}</ul>` : ""}
    ${m.status === "new" ? `<button class="primary" data-act="run-from-inbox">Run today's round</button>` : held ? `<button data-act="trust" data-id="${m.id}">It's genuine, act on it</button>` : ""}`;
}

function marked(text, checks) {
  let html = esc(text);
  for (const c of checks) {
    const bit = esc(c.snippet);
    if (bit && html.includes(bit) && !html.includes(`>${bit}<`)) html = html.replace(bit, `<mark title="${esc(c.memory)}">${bit}</mark>`);
  }
  return html;
}
const email = (subject, body, checks, plain) => `<div class="email${plain ? " plain" : ""}"><b>${marked(subject, checks)}</b><div>${marked(body, checks)}</div></div>`;
const checklist = (checks) => `<ul class="checks">${checks.map((c) => `<li class="${c.passed ? "" : "miss"}" title="${esc(c.memory)}">${esc(c.label)}</li>`).join("")}</ul>`;
const score = (checks) => checks.length ? `${checks.filter((c) => c.passed).length} of ${checks.length} rules` : "no rules learned yet";

function latestDraft(id) { return state.drafts.find((d) => d.invoice_id === id); }

function reviewHtml(d) {
  const changed = d.recalled_memories.length > 0;
  const head = changed
    ? `<div class="compare"><div><h3>Without memory <span>${score(d.baseline_checks)}</span></h3>${email(d.baseline_subject, d.baseline_body, [], true)}</div>
       <div><h3>With memory <span>${score(d.checks)}</span></h3>${email(d.subject, d.body, d.checks)}</div></div>${checklist(d.checks)}`
    : `<h3>First draft, nothing learned yet</h3>${email(d.subject, d.body, [], true)}<br>`;
  const foot = d.status === "approved"
    ? `<div class="sent"><p>Approved and recorded. Now send it your way:</p><div><a href="${esc(d.links.outlook)}" target="_blank" rel="noopener">Outlook</a><a href="${esc(d.links.gmail)}" target="_blank" rel="noopener">Gmail</a><a href="${esc(d.links.whatsapp)}" target="_blank" rel="noopener">WhatsApp</a><button data-act="copy-message" data-id="${esc(d.draft_id)}">Copy text</button></div></div>`
    : `<div class="review-actions"><button class="primary" data-act="approve" data-id="${esc(d.draft_id)}">Approve email</button>
       <form data-form="changes" data-id="${esc(d.draft_id)}"><label for="fix-${esc(d.draft_id)}">Not right? Say what to change. It's remembered for every client.</label>
       <div class="inline"><input id="fix-${esc(d.draft_id)}" name="text" maxlength="2000" autocomplete="off"><button>Change and remember</button></div></form></div>`;
  return `<div class="review">${head}${foot}<p class="writer">Written by ${esc(d.writer)}</p></div>`;
}

function renderPlan() {
  if (!state.plan) {
    $("plan").innerHTML = working ? "" : `<div class="empty">Nothing decided yet. Run today's round and each client appears here with a decision and the reason for it.</div>`;
    return;
  }
  $("plan").innerHTML = state.plan.items.map((i) => {
    const inv = state.invoices.find((r) => r.invoice_id === i.invoice_id);
    if (!inv) return "";
    const paid = inv.payment_status === "Paid";
    const d = paid ? null : latestDraft(i.invoice_id);
    const open = openDraft === i.invoice_id && d;
    const different = !paid && i.without_memory !== i.title;
    const title = paid ? "Paid" : d && d.status === "approved" ? "Approved" : i.title;
    const button = paid ? "" : d
      ? `<button data-act="toggle" data-id="${esc(i.invoice_id)}" aria-expanded="${!!open}">${open ? "Close" : d.status === "approved" ? "See email" : "Review email"}</button>`
      : i.action === "fix" ? `<button data-act="edit-invoice" data-id="${esc(i.invoice_id)}">Add details</button>`
        : `<button data-act="log-reply" data-id="${esc(i.invoice_id)}">Log a reply</button>`;
    return `<article class="item" data-item="${esc(i.invoice_id)}"><div class="item-head">
      <div class="who"><strong>${esc(i.client_name)}</strong><span>${money(inv.amount)}${inv.days_overdue ? `, ${plural(inv.days_overdue, "day")} late` : ""}</span></div>
      <div><p class="decision">${different ? `<s title="Decision without memory">${esc(i.without_memory)}</s><mark>${esc(title)}</mark>` : esc(title)}</p>
        <p class="why">${paid ? "The agent saved how this client paid." : esc(i.reason)}</p>
        ${!paid && i.evidence.length ? `<ul class="evidence">${i.evidence.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}</div>
      ${button}</div>${open ? reviewHtml(d) : ""}</article>`;
  }).join("");
}

function renderInvoices() {
  $("rows").innerHTML = state.invoices.map((r) => {
    const id = esc(r.invoice_id), paid = r.payment_status === "Paid";
    let status = r.days_until_due === null ? "No due date" : `Due ${niceDate(r.due_date)}`;
    if (paid) status = `<span class="good">Paid</span>`;
    else if (r.missing_fields.length) status = `<button class="link needs" data-act="edit-invoice" data-id="${id}">Add the ${esc(r.missing_fields.map((f) => ({ client_email: "email", due_date: "due date", service: "service", client_name: "name", amount: "amount" })[f] || f.replace("_", " ")).join(" and "))}</button><small>Needed before a reminder</small>`;
    else if (r.days_overdue) status = `<span class="late">${plural(r.days_overdue, "day")} late</span>`;
    if (r.claimed_paid) status += `<small>Client says it's paid</small>`;
    else if (r.dispute) status += `<small>On hold: ${esc(r.dispute)}</small>`;
    else if (r.promise_date) status += `<small>Promised by ${niceDate(r.promise_date)}</small>`;
    else if (r.broken_promises) status += `<small>${plural(r.broken_promises, "broken promise")}</small>`;
    const actions = paid ? `<button class="link" data-act="mark-unpaid" data-id="${id}">Mark unpaid</button>` : `<button data-act="draft" data-id="${id}">Write reminder</button> <button class="icon" data-act="more" data-id="${id}" aria-label="More for ${esc(r.client_name)}" title="More"><svg class="i" viewBox="0 0 24 24"><path d="M5 12h.01M12 12h.01M19 12h.01"/></svg></button>`;
    return `<tr><td><strong>${esc(r.client_name)}</strong><small>${esc(r.company)}</small></td><td class="for" data-label="For">${esc(r.service) || "<span class=\"soft\">No service yet</span>"}<small>${id}</small></td><td class="num" data-label="Amount">${money(r.amount)}</td><td class="status" data-label="Status">${status}</td><td class="num" data-label="Reminders">${r.reminder_count}</td><td class="acts">${actions}</td></tr>`;
  }).join("") || `<tr><td colspan="6">No invoices yet. Add one, or import your Excel sheet.</td></tr>`;
}

function renderMemory() {
  const { memories, traces, config } = state;
  $("bankInfo").textContent = `Behaviour and preferences only, in Hindsight bank ${config.bank}. Each client's history is used for that client alone.`;
  const groups = new Map([["", []]]);
  for (const m of memories) { if (!groups.has(m.client)) groups.set(m.client, []); groups.get(m.client).push(m); }
  $("memories").innerHTML = memories.length ? [...groups].filter(([, list]) => list.length).map(([name, list]) =>
    `<div class="group"><h2>${esc(name || "Your rules, for every client")}</h2><ul>${list.map((m) => `<li><span>${esc(m.content)}</span><small>${niceDate(m.happened_on)}</small><button class="icon" data-act="forget" data-id="${m.id}" aria-label="Forget this" title="Forget this"><svg class="i" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></li>`).join("")}</ul></div>`).join("")
    : `<div class="empty">Nothing learned yet. Approve an email, ask for a change or log a client's reply, and it appears here.</div>`;
  $("traces").innerHTML = traces.map((t) => `<li><b>${esc(t.op)}<span>${esc(t.mode)}, ${t.latency_ms} ms</span></b><code>${esc(t.endpoint)}</code><div>${esc(t.query_or_content)}</div><div class="muted">${esc(t.result_summary)}</div></li>`).join("") || `<li class="muted">No calls yet.</li>`;
}

function renderPicker() {
  const pick = $("learnPick"), before = pick.value;
  pick.innerHTML = state.invoices.filter((r) => r.payment_status !== "Paid" && r.due_date && r.service).map((r) => `<option value="${esc(r.invoice_id)}">${esc(r.client_name)}</option>`).join("");
  if ([...pick.options].some((o) => o.value === before)) pick.value = before;
}

async function loadCurve() {
  if (!$("learnPick").value) { $("curve").innerHTML = `<div class="empty">Add an unpaid invoice to see its learning curve.</div>`; return; }
  curve = await get(`/api/learning/${encodeURIComponent($("learnPick").value)}`);
  curveStep = curve.steps.length - 1;
  renderCurve();
}

function renderCurve() {
  const W = 1000, H = 250, left = 60, right = 60, top = 40, bottom = 190, steps = curve.steps, total = steps[0].total || 1;
  const x = (i) => left + (i * (W - left - right)) / (steps.length - 1);
  const y = (s) => bottom - (s.followed / total) * (bottom - top);
  const points = steps.map((s, i) => `${x(i)},${y(s)}`).join(" ");
  const dots = steps.map((s, i) => `<g role="button" tabindex="0" data-act="step" data-step="${i}" aria-label="After ${s.interactions} interactions, ${s.followed} of ${total} rules followed">
    <rect x="${x(i) - 60}" y="10" width="120" height="${H - 10}" fill="transparent"/><circle cx="${x(i)}" cy="${y(s)}" r="9" class="${i === curveStep ? "on" : ""}"/>
    <text class="score" x="${x(i)}" y="${y(s) - 18}" text-anchor="middle">${s.followed} of ${total}</text>
    <text x="${x(i)}" y="${bottom + 30}" text-anchor="middle">${s.interactions ? plural(s.interactions, "interaction") : "No memory"}</text></g>`).join("");
  const s = steps[curveStep];
  $("curve").innerHTML = `<div class="chart"><svg viewBox="0 0 ${W} ${H}" aria-label="Rules followed as the agent learns"><line class="grid" x1="${left - 40}" x2="${W - right + 40}" y1="${bottom}" y2="${bottom}"/><polyline class="path" points="${points}"/>${dots}</svg></div>
    <div class="step-detail"><div><h3>${s.interactions ? `The email after ${plural(s.interactions, "interaction")}` : "The email with no memory"}</h3>${email(s.subject, s.body, s.interactions ? s.checks : [])}</div>
    <div><h3>Rules followed</h3>${checklist(s.checks)}${s.learned.length ? `<h3>Learned since the step before</h3><ul class="evidence">${s.learned.map((l) => `<li>${esc(l)}</li>`).join("")}</ul>` : ""}</div></div>
    <p class="writer">All five versions come from the built-in composer, so a model can't explain the improvement.</p>`;
}

function showTab(name) {
  for (const s of document.querySelectorAll("main > section")) s.hidden = s.id !== name;
  for (const b of document.querySelectorAll(".side [data-tab]")) b.toggleAttribute("aria-current", b.dataset.tab === name);
  scrollTo({ top: 0 });
  $("toast").classList.remove("show");
  if (name === "results") Promise.all([loadCurve(), renderResults()]).catch((e) => toast(e.message));
}

/* One dialog for every form. Fields: [name, label, type, value, hint] or a pair of them. */
function openDialog(title, intro, fields, action, onSave, danger) {
  const input = ([name, label, type, value, hint]) => `<div><label for="f-${name}">${label}</label>${type === "textarea"
    ? `<textarea id="f-${name}" name="${name}" rows="4" maxlength="2000">${esc(value)}</textarea>`
    : type === "money" ? `<input id="f-${name}" name="${name}" type="text" inputmode="decimal" placeholder="18,500" value="${esc(value)}" autocomplete="off">`
    : `<input id="f-${name}" name="${name}" type="${type}" value="${esc(value)}" ${type === "number" ? 'min="0" step="any"' : ""} autocomplete="${type === "password" ? (name === "current" ? "current-password" : "new-password") : "off"}">`}${hint ? `<small>${hint}</small>` : ""}</div>`;
  const form = $("dialogForm");
  form.innerHTML = `<h2>${esc(title)}</h2><p class="muted">${esc(intro)}</p><div class="dialog-fields">${fields.map((f) => Array.isArray(f[0]) ? `<div class="pair">${f.map(input).join("")}</div>` : input(f)).join("")}</div>
    <p class="error" id="dialogError" role="alert"></p><div class="dialog-actions"><button type="button" data-act="close-dialog">Cancel</button><button class="${danger ? "danger" : "primary"}" data-save>${esc(action)}</button></div>`;
  form.onsubmit = async (e) => {
    e.preventDefault();
    const button = form.querySelector("[data-save]");
    button.disabled = true;
    form.querySelector(".error").textContent = "";
    form.querySelectorAll("[aria-invalid]").forEach((x) => x.removeAttribute("aria-invalid"));
    try { if (await onSave(Object.fromEntries(new FormData(form))) !== true) $("dialog").close(); }
    catch (err) {
      form.querySelector(".error").textContent = err.message;
      const bad = err.field && form.querySelector(`[name="${err.field}"]`);
      if (bad) { bad.setAttribute("aria-invalid", "true"); bad.setAttribute("aria-describedby", "dialogError"); bad.focus(); }
    }
    finally { button.disabled = false; }
  };
  if (!$("dialog").open) $("dialog").showModal();
  if (danger) form.querySelector("[data-act=close-dialog]").focus();
}

function askForToken() {
  openDialog("Enter the access token", "This PayFlow is protected. The token is the APP_ACCESS_TOKEN value set on the server.", [["token", "Access token", "password", ""]], "Continue",
    async ({ token }) => { sessionStorage.setItem("payflow-token", token.trim()); await refresh(); });
}

// "₹18,500", "18 500", "25k", "1.5 lakh", "2 cr" -> rupees. NaN when it isn't a number.
function readAmount(text) {
  let t = String(text || "").toLowerCase().replace(/₹|rs\.?|inr|\/-|,|\s/g, "");
  if (!t) return 0;
  const unit = { k: 1e3, thousand: 1e3, l: 1e5, lac: 1e5, lakh: 1e5, lakhs: 1e5, cr: 1e7, crore: 1e7, crores: 1e7 };
  const m = t.match(/^(\d+(?:\.\d+)?)([a-z]*)$/);
  if (!m || (m[2] && !unit[m[2]])) return NaN;
  return Math.round(Number(m[1]) * (unit[m[2]] || 1) * 100) / 100;
}

function invoiceDialog(inv) {
  const v = inv || {};
  openDialog(inv ? `Edit ${inv.invoice_id}` : "Add invoice", "Amounts, emails and dates stay in the ledger.", [
    [["client_name", "Client name", "text", v.client_name], ["company", "Company", "text", v.company]],
    ["client_email", "Client email", "email", v.client_email], ["service", "What it's for", "text", v.service],
    [["amount", "Amount in rupees", "money", v.amount ? Number(v.amount).toLocaleString("en-IN") : "", "You can type 18,500, ₹18,500, 25k or 1.5 lakh."], ["due_date", "Due date", "date", v.due_date]],
  ], inv ? "Save changes" : "Add invoice", async (data) => {
    const fail = (field, text) => { const e = new Error(text); e.field = field; throw e; };
    data.client_name = data.client_name.trim();
    if (!data.client_name) fail("client_name", "Enter the client's name.");
    data.amount = readAmount(data.amount);
    if (!(data.amount > 0)) fail("amount", data.amount === 0 ? "Enter an amount above zero." : "Enter the amount as a number, like 18,500.");
    data.client_email = data.client_email.trim();
    if (data.client_email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(data.client_email)) fail("client_email", "Check the email address. It should look like name@company.com.");
    if (inv) await request(`/api/invoices/${encodeURIComponent(inv.invoice_id)}`, { method: "PATCH", json: data });
    else await post("/api/invoices", data);
    if (state.plan) await post("/api/round");
    await refresh();
    toast(inv ? "Invoice saved." : "Invoice added.");
  });
}

const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const week = (name, chosen) => DAY_NAMES.map((d, i) => `<label><input type="checkbox" name="${name}" value="${i}" ${chosen.includes(i) ? "checked" : ""}><span>${d}</span></label>`).join("");
function renderConnect() {
  const c = state.config, first = c.models.find((m) => m.first);
  $("modelNow").textContent = first ? `${first.name} writes first. Any others you connect are backups.` : "No model connected, so the built-in writer is used. Connect any model for freer writing and chat.";
  $("models").innerHTML = [...c.models].sort((a, b) => b.first - a.first || b.ready - a.ready).map((m) => `<li><div><b>${esc(m.name)}</b><span>${esc(m.ready ? m.model : m.note)}</span></div>${m.ready ? `<em>${m.first ? "Used first" : "Backup"}</em>` : ""}<button data-act="edit-model" data-id="${m.id}">${m.ready ? "Change" : "Connect"}</button></li>`).join("");
  $("memoryNow").textContent = c.memory_mode === "hindsight-cloud" ? "Connected to Hindsight Cloud." : c.hindsight_key_configured ? "A key is set, but Hindsight isn't answering. PayFlow is using its local copy." : "Using a local memory on this computer. Add a Hindsight key to keep it in the cloud.";
  $("mcpUrl").value = `${location.origin}/mcp`;
  if (document.activeElement && document.activeElement.closest("#connect form")) return; // don't overwrite what's being typed
  $("gap").value = c.limits.gap_days; $("most").value = c.limits.max_reminders; $("quiet").innerHTML = week("quiet", c.limits.quiet_days);
  $("autoOn").checked = !!c.schedule.on; $("autoTime").value = c.schedule.time || "09:00"; $("autoDays").innerHTML = week("days", c.schedule.days || [0, 1, 2, 3, 4]);
  $("oName").value = c.owner_name; $("oUpi").value = c.owner_upi_id;
  $("nUrl").placeholder = c.n8n_configured ? "Saved. Paste a new address to replace it." : "https://you.app.n8n.cloud/webhook/payflow-approved";
  $("n8nState").textContent = c.n8n_configured ? "Connected" : "Not connected"; $("n8nState").className = "chip" + (c.n8n_configured ? " on" : "");
  $("n8nDrop").hidden = !c.n8n_configured; $("n8nTest").disabled = !c.n8n_configured;
  const demo = Boolean(me.demo); document.querySelectorAll("#n8nPanel [data-act=show-secret], #n8nPanel [data-act=copy-secret], #n8nPanel [data-act=new-secret]").forEach((x) => { x.disabled = demo; }); $("tUrl").placeholder = c.teams_configured ? "Set. Leave empty to keep it." : ""; $("hKey").placeholder = c.hindsight_key_configured ? "Set. Leave empty to keep it." : "";
}
async function loadSecret() {
  if ($("n8nSecret").value) return;
  const r = await get("/api/n8n/setup"); $("n8nSecret").value = r.secret;
}
const saves = {
  n8n: async (f) => {
    const url = f.elements.n8n_webhook_url.value.trim();
    if (!url) throw new Error("Paste the Production URL from the Webhook node first.");
    await loadSecret();
    await post("/api/settings", { n8n_webhook_url: url, keep: true }); f.elements.n8n_webhook_url.value = "";
    setTimeout(() => $("n8nTest").focus(), 50);
    return "Saved. Now send a test to check it.";
  },
  settings: async (f) => {
    const data = Object.fromEntries(new FormData(f)); data.keep = f.elements.keep.checked;
    const r = await post("/api/settings", data); f.querySelectorAll("input[type=password], #nUrl, #tUrl").forEach((i) => { i.value = ""; });
    return r.hindsight ? (r.hindsight.ok ? "Hindsight works. Memory is now in the cloud." : "Hindsight didn't accept that. Check the key and your credits.") : "Saved.";
  },
  limits: async (f) => { const d = new FormData(f); await post("/api/limits", { gap_days: Number(d.get("gap_days")), max_reminders: Number(d.get("max_reminders")), quiet_days: d.getAll("quiet").map(Number) }); if (state.plan) await post("/api/round"); return "Rules saved. The agent follows them from now on."; },
  schedule: async (f) => {
    const d = new FormData(f), on = $("autoOn").checked, days = d.getAll("days").map(Number);
    if (on && !days.length) throw new Error("Pick at least one day.");
    await post("/api/schedule", { on, time: d.get("time") || "09:00", days: days.length ? days : [0] });
    return on ? `The agent will run at ${d.get("time")}. Keep PayFlow open.` : "The daily round is off.";
  },
};
let offered = [], recommended = "", listTimer = 0, listAsked = "";
function drawOffered() {
  const q = $("f-model").value.trim().toLowerCase(), exact = offered.some((n) => n.toLowerCase() === q);
  const list = offered.filter((n) => exact || n.toLowerCase().includes(q)).sort((a, b) => (b === recommended) - (a === recommended)).slice(0, 80);
  $("modelPick").hidden = !offered.length;
  $("modelPick").innerHTML = list.map((n) => `<button type="button" role="option" data-act="pick-model" data-name="${esc(n)}" aria-selected="${n.toLowerCase() === q}">${esc(n)}${n === recommended ? ` <em>Recommended</em>` : ""}</button>`).join("") || `<p class="muted">No model has that in its name.</p>`;
}
// Ask the service which models this key can use. Runs by itself once a key is pasted, so nobody types a model name.
async function loadModels(id, quiet) {
  const key = $("f-key")?.value.trim() || "", url = $("f-url")?.value.trim() || "", ask = `${id}|${key}|${url}`;
  if (quiet && ask === listAsked) return;
  listAsked = ask;
  $("modelHint").textContent = "Finding the models your key can use…";
  $("modelHint").className = "";
  try {
    const { models } = await post(`/api/models/${id}/list`, { key, url });
    if (ask !== listAsked) return; // a newer key was typed meanwhile
    offered = models;
    const current = $("f-model").value;
    if (!models.includes(current)) $("f-model").value = models.includes(recommended) ? recommended : models.length === 1 ? models[0] : "";
    drawOffered();
    $("modelHint").textContent = models.length ? `${$("f-key")?.value.trim() || state.config.models.find((x) => x.id === id).has_key ? "Key works. " : ""}${plural(models.length, "model")} available. Pick one below, or type to search.` : "It's running, but no models are installed yet.";
    $("modelHint").className = models.length ? "ok" : "";
  } catch (e) { if (ask === listAsked) { $("modelHint").textContent = e.message; $("modelHint").className = "bad"; } }
}
function modelDialog(id) {
  const m = state.config.models.find((x) => x.id === id), hosted = me.hosted;
  recommended = m.model || ""; offered = []; listAsked = "";
  const fields = [];
  if (m.asks_url) fields.push(["url", "Address", "text", m.url, id === "azure" ? "Like https://your-name.openai.azure.com" : id === "custom" ? "The part before /chat/completions, often ending in /v1" : `Where ${m.name} runs. Change it only if you moved it.`]);
  if (m.needs_key || id === "custom") fields.push(["key", "API key", "password", "", m.has_key ? "Saved. Paste a new one to replace it." : id === "custom" ? "Leave empty if it doesn't need one" : "Paste it here. The list of models appears by itself."]);
  fields.push(["model", id === "azure" ? "Deployment name" : "Model", "text", m.model, id === "azure" ? "The name you gave the deployment in Azure" : ""]);
  const where = m.key_url ? ` <a href="${esc(m.key_url)}" target="_blank" rel="noopener">${m.needs_key ? `Get a ${esc(m.name)} key` : `Get ${esc(m.name)}`}</a>` : "";
  openDialog(`${m.ready ? "Change" : "Connect"} ${m.name}`, `${m.note}.`, fields, "Save and test", async (d) => {
    if (!d.model.trim()) { const e = new Error(offered.length ? "Pick a model from the list." : "Enter the model name."); e.field = "model"; throw e; }
    const r = await post(`/api/models/${id}`, { key: d.key || "", url: d.url || "", model: d.model, first: $("mFirst").checked, keep: hosted || $("mKeep").checked });
    await refresh();
    if (!r.ok) throw new Error(m.needs_key ? `Saved, but ${r.name} didn't answer. Check the key, the model name and your credits.` : `Saved, but ${r.name} didn't answer. Make sure it's running and the model is downloaded.`);
    toast(`${r.name} works. It writes your emails from now on.`);
  });
  $("dialogForm").querySelector("p.muted").insertAdjacentHTML("beforeend", where + (hosted && m.needs_key ? ` Your key is locked with encryption and used only by your account.` : ""));
  const box = document.querySelector(".dialog-fields");
  if (id !== "azure") {
    $("f-model").addEventListener("input", drawOffered);
    $("f-model").setAttribute("autocomplete", "off");
    box.lastElementChild.insertAdjacentHTML("beforeend", `<small id="modelHint" role="status"></small><div class="picklist" id="modelPick" role="listbox" aria-label="Models" hidden></div><button type="button" class="link" data-act="load-models" data-id="${id}">Refresh the list</button>`);
    const later = () => { clearTimeout(listTimer); listTimer = setTimeout(() => loadModels(id, true), 600); };
    $("f-key")?.addEventListener("input", () => { if ($("f-key").value.trim().length >= 16) later(); });
    $("f-key")?.addEventListener("paste", later);
    $("f-url")?.addEventListener("change", later);
    if (m.has_key || !m.needs_key) loadModels(id, true); // a saved key or a local model: list straight away
    else $("modelHint").textContent = "Paste your key and the models it can use appear here.";
  }
  box.insertAdjacentHTML("beforeend", `<div><label class="tick"><input type="checkbox" id="mFirst" ${m.first || !state.config.llm_configured ? "checked" : ""}>Use this one first</label>${hosted ? `<input type="checkbox" id="mKeep" checked hidden>` : `<label class="tick"><input type="checkbox" id="mKeep" checked>Keep this after a restart, in the .env file on this computer</label>`}${m.ready ? `<button type="button" class="link" data-act="drop-model" data-id="${id}">Disconnect ${esc(m.name)}</button>` : ""}</div>`);
  (m.needs_key && !m.has_key ? $("f-key") : $("f-model"))?.focus();
}
async function renderResults() {
  const r = await get("/api/results");
  const figure = (name, value, note) => `<div><dt>${name}</dt><dd>${value}</dd><p>${note}</p></div>`;
  $("figures").innerHTML = figure("Collected", money(r.collected), `${plural(r.paid_count, "invoice")} marked as paid`)
    + figure("Reminders held back", r.held_back, "Times a plain rule would have emailed, and the agent chose not to")
    + figure("Fakes blocked", r.blocked, "Messages stopped before they reached memory")
    + figure("Emails approved", r.approved, r.corrected ? `${plural(r.corrected, "draft")} corrected, each one now a rule` : "None needed a correction");
  const names = Object.fromEntries(state.config.models.map((m) => [m.id, m.name]));
  $("usage").textContent = r.usage.length ? `AI used: ${r.usage.map((u) => `${names[u.model] || u.model}, ${plural(u.calls, "call")} and ${u.tokens.toLocaleString("en-IN")} tokens`).join("; ")}.` : "AI used: none so far. The built-in writer costs nothing.";
  $("sealed").textContent = r.intact ? `${plural(r.event_count, "entry")}, each sealed to the one before it. The seals match, so nothing has been edited.` : "The seals don't match. Someone changed a past entry outside PayFlow.";
  $("sealed").className = r.intact ? "" : "late";
  $("record").innerHTML = r.events.map((e) => `<li><time datetime="${esc(e.at)}">${new Date(e.at).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" })}</time><div><b>${esc(e.who)}: ${esc(e.what[0].toLowerCase() + e.what.slice(1))}${e.client ? `, ${esc(e.client)}` : ""}</b>${e.detail ? `<p>${esc(e.detail)}</p>` : ""}</div></li>`).join("");
}
function rightsDialog(inv) {
  const c = state.config, guess = new Date((inv.due_date || new Date().toISOString().slice(0, 10)) + "T00:00"); guess.setDate(guess.getDate() - 30);
  const iso = `${guess.getFullYear()}-${String(guess.getMonth() + 1).padStart(2, "0")}-${String(guess.getDate()).padStart(2, "0")}`;
  openDialog("Late payment rights in India", "For micro and small enterprises registered on Udyam. Traders and medium enterprises may not be covered. This is an estimate and not legal advice.", [
    ["accepted", `When did ${inv.client_name} accept the work?`, "date", iso, "Usually the day you delivered it"],
    ["bank_rate", "RBI bank rate, in percent", "number", c.bank_rate, `${c.bank_rate}% since ${c.bank_rate_since}. Check for a newer one.`],
  ], "Work it out", async (d) => {
    const r = await post(`/api/invoices/${inv.invoice_id}/rights`, { accepted: d.accepted, bank_rate: Number(d.bank_rate), written_terms: $("written").checked });
    $("claim").innerHTML = r.days_late ? `<p><b>${money(r.interest)} in interest so far</b>It had to be paid by ${niceDate(r.pay_by)}, ${plural(r.days_late, "day")} ago. Interest runs at ${r.annual_rate}% a year, added monthly. Total due: ${money(r.total)}.</p><label for="notice">A formal notice you can edit</label><textarea id="notice" rows="9">${esc(r.notice)}</textarea><button type="button" data-act="copy-notice">Copy notice</button><small>Still unpaid? You can file on the government's MSME Samadhaan portal.</small>`
      : `<p><b>Not late under this law yet</b>They have until ${niceDate(r.pay_by)}.</p>`;
    $("claim").scrollIntoView({ block: "nearest" });
    return true;
  });
  document.querySelector(".dialog-fields").insertAdjacentHTML("beforeend", `<label class="tick"><input type="checkbox" id="written" checked>We agreed the payment date in writing</label><div id="claim" class="claim" role="status"></div>`);
}

function say(text, mine) {
  const p = document.createElement("p");
  p.textContent = text; if (mine) p.className = "me";
  $("chat").append(p); $("chat").scrollTop = $("chat").scrollHeight;
  return p;
}
async function ask(text) {
  say(text, true);
  const wait = say("Thinking…");
  try { wait.textContent = (await post("/api/chat", { text })).reply; } catch (e) { wait.textContent = e.message; }
  await refresh();
  $("chat").scrollTop = $("chat").scrollHeight;
}

const actions = {
  "run-round": async () => { await runLive(); await refresh(); const first = state.plan && state.plan.items.find((i) => i.action === "send"); openDraft = first ? first.invoice_id : null; renderPlan(); },
  "run-from-inbox": async () => { showTab("today"); await actions["run-round"](); },
  "open-item": async (b) => { const d = latestDraft(b.dataset.id); if (d) { openDraft = b.dataset.id; renderPlan(); } if (state.plan) focusItem(b.dataset.id); else toast("Run today's round first."); },
  "why-cash": async (b) => { const r = state.plan.cash.rows.find((x) => x.invoice_id === b.dataset.id); toast(`${r.client_name}, ${money(r.amount)} around ${niceDate(r.date)}. ${r.why}`); },
  "open-message": async (b) => { openMessage = Number(b.dataset.id); renderInbox(); document.querySelector(`.threads [data-id="${openMessage}"]`).focus({ preventScroll: true }); if (innerWidth <= 860) $("message").scrollIntoView({ block: "start" }); },
  "trust": async (b) => openDialog("Act on this message?", "Only do this if you confirmed it with the client another way, such as a phone call. PayFlow still won't send money or mark anything as paid.", [], "Yes, it's genuine", async () => { const r = await post(`/api/messages/${b.dataset.id}/trust`); await refresh(); toast(r.outcome); }),
  "check-message": async () => {
    openDialog("Check a reply", "Paste a reply you received. The agent checks it, then learns from it only if it's safe.", [["sender", "Sender's email address", "text", "", "Copy the full address, so a copycat can be spotted"], ["text", "Message", "textarea", ""]], "Check it", async (data) => {
      if (!data.text.trim()) throw new Error("Paste the message first.");
      const r = await post("/api/messages", { invoice_id: $("f-invoice").value, sender: data.sender, text: data.text });
      openMessage = r.id; await refresh(); toast(r.outcome);
    });
    document.querySelector(".dialog-fields").insertAdjacentHTML("afterbegin", `<div><label for="f-invoice">Which invoice?</label><select id="f-invoice">${state.invoices.filter((r) => r.payment_status !== "Paid").map((r) => `<option value="${esc(r.invoice_id)}">${esc(r.client_name)}, ${esc(r.invoice_id)}</option>`).join("")}</select></div>`);
  },
  "share-teams": async () => { await post("/api/round/teams"); toast("Shared to Teams."); },
  "stage": async (b) => setStage(b.dataset.stage),
  "toggle": async (b) => { openDraft = openDraft === b.dataset.id ? null : b.dataset.id; renderPlan(); },
  "approve": async (b) => {
    const r = await post(`/api/drafts/${b.dataset.id}/approve`);
    await refresh();
    toast(r.delivered === true ? "Approved and sent through n8n." : r.delivered === false ? "Approved, but n8n didn't respond. Send it from Outlook or Gmail." : "Approved. The next reminder is set for 3 days from now.");
  },
  "draft": async (b) => {
    const r = await post(`/api/invoices/${b.dataset.id}/draft`);
    if (r.blocked) return toast(r.reason);
    if (!state.plan || !state.plan.items.some((i) => i.invoice_id === b.dataset.id)) await post("/api/round");
    openDraft = b.dataset.id; await refresh();
    if (!latestDraft(b.dataset.id)) { await post(`/api/invoices/${b.dataset.id}/draft`); await refresh(); }
    showTab("today"); if (r.note) toast(r.note);
  },
  "log-reply": async (b) => {
    const inv = state.invoices.find((r) => r.invoice_id === b.dataset.id);
    openDialog(`What did ${inv.client_name} reply?`, "Paste the reply. PayFlow looks for a payment date or a problem, and remembers whether promises are kept.", [["text", "Client's reply", "textarea", ""]], "Save reply", async ({ text }) => {
      if (!text.trim()) throw new Error("Paste the reply first.");
      const r = await post(`/api/invoices/${inv.invoice_id}/reply`, { text });
      if (state.plan) await post("/api/round");
      await refresh(); toast(r.message);
    });
  },
  "mark-paid": async (b) => {
    const id = b.dataset.id, r = await post(`/api/invoices/${encodeURIComponent(id)}/mark-paid`); await refresh();
    toast(`${id} marked as paid. ${r.learned ? `Remembered: ${r.learned}` : ""}`, async () => { await post(`/api/invoices/${encodeURIComponent(id)}/mark-unpaid`); await refresh(); toast(`${id} is open again.`); });
  },
  "mark-unpaid": async (b) => { await post(`/api/invoices/${encodeURIComponent(b.dataset.id)}/mark-unpaid`); await refresh(); toast(`${b.dataset.id} is open again. Reminders start from today.`); },
  "clear-dispute": async (b) => { await post(`/api/invoices/${b.dataset.id}/clear-dispute`); await refresh(); toast("Hold cleared. Reminders are back on."); },
  "add-invoice": async () => invoiceDialog(), "close-dialog": async () => $("dialog").close(),
  "go-connect": async () => { showTab("connect"); setTimeout(() => { const f = $("oUpi"); if (f && !f.value) f.focus(); }, 50); },
  "delete-invoice": async (b) => {
    const r = state.invoices.find((x) => x.invoice_id === b.dataset.id);
    openDialog(`Delete ${r.invoice_id} for ${r.client_name}?`, `This removes the invoice for ${money(r.amount)}, its drafts and logged replies. What PayFlow learned about ${r.client_name} stays in memory. This can't be undone.`, [], "Delete invoice",
      async () => { await request(`/api/invoices/${encodeURIComponent(r.invoice_id)}`, { method: "DELETE" }); await refresh(); toast(`Deleted ${r.invoice_id}.`); }, true);
  },
  "edit-invoice": async (b) => invoiceDialog(state.invoices.find((r) => r.invoice_id === b.dataset.id)),
  "import": async () => $("importFile").click(),
  "export": async () => { const a = document.createElement("a"); a.href = URL.createObjectURL(await (await request("/api/invoices/export.xlsx")).blob()); a.download = "payflow_invoices.xlsx"; a.click(); URL.revokeObjectURL(a.href); },
  "own-data": async () => openDialog("Clear the sample data?", "This removes the sample invoices, drafts and local memories, so you can start with your own.", [], "Clear sample data", async () => { await post("/api/demo/reset", { stage: "own" }); await refresh(); toast("Cleared. Add or import your invoices."); }, true),
  "ask": async (b) => ask(b.textContent),
  "more": async (b) => {
    const r = state.invoices.find((x) => x.invoice_id === b.dataset.id), id = esc(r.invoice_id), menu = $("menu"), at = b.getBoundingClientRect();
    menu.innerHTML = `<button data-act="log-reply" data-id="${id}">Log a reply</button><button data-act="client-page" data-id="${id}">Open payment page</button>${r.days_overdue ? `<button data-act="rights" data-id="${id}">Late payment rights</button>` : ""}<button data-act="mark-paid" data-id="${id}">Mark paid</button><button data-act="edit-invoice" data-id="${id}">Edit details</button>${r.dispute || r.claimed_paid ? `<button data-act="clear-dispute" data-id="${id}">Clear hold</button>` : ""}<button data-act="delete-invoice" data-id="${id}" class="danger-text">Delete invoice</button>`;
    menu.showPopover();
    menu.style.left = Math.max(8, Math.min(innerWidth - menu.offsetWidth - 8, at.right - menu.offsetWidth)) + "px";
    menu.style.top = (at.bottom + menu.offsetHeight + 8 > innerHeight ? at.top - menu.offsetHeight - 4 : at.bottom + 4) + "px";
    menu.querySelector("button").focus();
  },
  "client-page": async (b) => { window.open("/pay/" + state.invoices.find((r) => r.invoice_id === b.dataset.id).pay_token, "_blank", "noopener"); },
  "copy-message": async (b) => { await navigator.clipboard.writeText(state.drafts.find((d) => d.draft_id === b.dataset.id).links.text); toast("Copied. Paste it anywhere."); },
  "forget": async (b) => {
    const m = state.memories.find((x) => x.id === Number(b.dataset.id));
    openDialog("Forget this memory?", `“${m.content}” will no longer shape any decision or email.`, [], "Forget it", async () => { await request(`/api/memories/${m.id}`, { method: "DELETE" }); await refresh(); toast("Forgotten."); }, true);
  },
  "open-palette": async () => openPalette(),
  "rights": async (b) => rightsDialog(state.invoices.find((r) => r.invoice_id === b.dataset.id)),
  "copy-notice": async () => { await navigator.clipboard.writeText($("notice").value); toast("Notice copied."); },
  "copy-text": async (b) => { await navigator.clipboard.writeText(b.dataset.text); toast("Copied."); },
  "show-secret": async (b) => { await loadSecret(); const f = $("n8nSecret"), show = f.type === "password"; f.type = show ? "text" : "password"; b.textContent = show ? "Hide" : "Show"; },
  "copy-secret": async () => { await loadSecret(); await navigator.clipboard.writeText($("n8nSecret").value); toast("Secret copied. Paste it as the value of the Header Auth credential."); },
  "new-secret": async () => openDialog("Make a new n8n secret?", "The old secret stops working at once. You'll need to paste the new one into the Header Auth credential in n8n.", [], "Make a new secret",
    async () => { const r = await post("/api/n8n/secret"); $("n8nSecret").value = r.secret; toast("New secret made. Copy it into n8n."); }, true),
  "test-n8n": async (b) => {
    b.disabled = true; $("n8nResult").textContent = "Sending a test…"; $("n8nResult").className = "";
    try { const r = await post("/api/n8n/test"); $("n8nResult").textContent = r.detail; $("n8nResult").className = r.ok ? "ok" : "bad"; }
    catch (err) { $("n8nResult").textContent = err.message; $("n8nResult").className = "bad"; }
    finally { b.disabled = false; }
  },
  "drop-n8n": async () => openDialog("Disconnect n8n?", "Approved emails will open in Outlook, Gmail or WhatsApp for you to send instead. Your workflow in n8n stays as it is.", [], "Disconnect n8n",
    async () => { await request("/api/n8n", { method: "DELETE" }); await refresh(); toast("n8n disconnected."); }, true),
  "copy-mcp": async () => { await navigator.clipboard.writeText($("mcpUrl").value); toast("Address copied."); },
  "edit-model": async (b) => modelDialog(b.dataset.id),
  "pick-model": async (b) => { $("f-model").value = b.dataset.name; drawOffered(); $("f-model").removeAttribute("aria-invalid"); },
  "load-models": async (b) => loadModels(b.dataset.id, false),
  "drop-model": async (b) => { await request(`/api/models/${b.dataset.id}`, { method: "DELETE" }); $("dialog").close(); await refresh(); toast("Disconnected, and its key was removed from this computer."); },
  "export-record": async () => { const a = document.createElement("a"); a.href = URL.createObjectURL(await (await request("/api/record.csv")).blob()); a.download = "payflow_activity.csv"; a.click(); URL.revokeObjectURL(a.href); },
  "step": async (b) => { curveStep = Number(b.dataset.step); renderCurve(); },
};

async function act(el) {
  if (el.disabled) return;
  el.disabled = true;
  try { await actions[el.dataset.act](el); } catch (e) { toast(e.message); } finally { el.disabled = false; }
}
document.addEventListener("click", (e) => {
  const tab = e.target.closest("[data-tab]"); if (tab) return showTab(tab.dataset.tab);
  const el = e.target.closest("[data-act]"); if (!el) return;
  if (el.closest("#menu")) $("menu").hidePopover();
  act(el);
});
document.addEventListener("keydown", (e) => {
  const step = e.target.closest?.("[data-act=step]");
  if (step && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); const i = step.dataset.step; act(step).then(() => document.querySelector(`[data-step="${i}"]`)?.focus()); }
});
document.addEventListener("submit", async (e) => {
  const f = e.target;
  if (f.id === "dialogForm") return;
  e.preventDefault();
  if (f.dataset.save) {
    const b = f.querySelector("button.primary"); b.disabled = true; document.activeElement.blur();
    try { const done = await saves[f.dataset.save](f); await refresh(); toast(done); } catch (err) { toast(err.message); } finally { b.disabled = false; }
    return;
  }
  const input = f.querySelector("input"), text = input.value.trim(), button = f.querySelector("button");
  if (!text) { input.focus(); return toast(f.id === "chatForm" ? "Type a question first." : "Type what to remember first."); }
  button.disabled = true;
  try {
    if (f.id === "chatForm") { input.value = ""; await ask(text); }
    if (f.id === "ruleForm") { await post("/api/memories", { text }); input.value = ""; await refresh(); toast("Saved. Every new email will follow it."); }
    if (f.dataset.form === "changes") {
      const r = await post(`/api/drafts/${f.dataset.id}/changes`, { text });
      await refresh();
      toast(r.applied ? "Rewritten, and remembered for every client." : "Remembered. The built-in writer can't apply this wording, so connect a model to use it.");
    }
  } catch (err) { toast(err.message); } finally { button.disabled = false; }
});
$("learnPick").addEventListener("change", () => loadCurve().catch((e) => toast(e.message)));
$("importFile").addEventListener("change", async (e) => {
  const file = e.target.files[0]; if (!file) return;
  try { const r = await (await request("/api/invoices/import", { method: "POST", body: file })).json(); await refresh(); toast(`${plural(r.added, "invoice")} added${r.skipped ? `, ${r.skipped} already in the ledger` : ""}${r.unusable ? `, ${plural(r.unusable, "row")} skipped because the amount was missing` : ""}.`); }
  catch (err) { toast(err.message); } finally { e.target.value = ""; }
});
/* ---------- search and commands ---------- */
let found = [], pick = 0;
function openPalette() { $("paletteInput").value = ""; fillPalette(); $("palette").showModal(); $("paletteInput").focus(); }
function fillPalette() {
  const q = $("paletteInput").value.trim().toLowerCase(), has = (text) => text.toLowerCase().includes(q);
  const pages = [["today", "Today"], ["inbox", "Replies"], ["invoices", "Invoices"], ["memory", "Memory"], ["results", "Results"], ["connect", "Connections"]];
  const commands = [["run-round", "Run today's round"], ["check-message", "Check a reply for fraud"], ["add-invoice", "Add invoice"], ["import", "Import Excel or CSV"], ["export", "Export to Excel"], ["start-tour", "Take the tour"]];
  found = [
    ...state.invoices.filter((r) => q && has(`${r.client_name} ${r.company} ${r.invoice_id} ${r.service}`)).sort((a, b) => b.client_name.toLowerCase().startsWith(q) - a.client_name.toLowerCase().startsWith(q)).slice(0, 5).map((r) => ({ name: r.client_name, hint: `${money(r.amount)}, ${r.invoice_id}`, run: () => { showTab("today"); if (state.plan && r.payment_status !== "Paid") { if (latestDraft(r.invoice_id)) { openDraft = r.invoice_id; renderPlan(); } focusItem(r.invoice_id); } else showTab("invoices"); } })),
    ...commands.filter(([, n]) => has(n)).map(([act, name]) => ({ name, hint: "Do it", run: () => { if (act === "run-round") showTab("today"); return actions[act]({ dataset: {} }); } })),
    ...pages.filter(([, n]) => has(n)).map(([tab, name]) => ({ name, hint: "Go to page", run: () => showTab(tab) })),
  ];
  if (q) found.push({ name: `Ask: ${$("paletteInput").value.trim()}`, hint: "PayFlow answers", run: ((text) => () => { showTab("today"); $("chat").scrollIntoView({ block: "center" }); return ask(text); })($("paletteInput").value.trim()) });
  pick = 0; drawPalette();
}
function drawPalette() {
  $("paletteList").innerHTML = found.map((f, i) => `<li role="option" id="p${i}" data-pick="${i}" aria-selected="${i === pick}"><b>${esc(f.name)}</b><span>${esc(f.hint)}</span></li>`).join("");
  $("paletteInput").setAttribute("aria-activedescendant", `p${pick}`);
  $(`p${pick}`)?.scrollIntoView({ block: "nearest" });
}
function choose(i) { const f = found[i]; $("palette").close(); if (f) Promise.resolve(f.run()).catch((e) => toast(e.message)); }
$("paletteInput").addEventListener("input", fillPalette);
$("paletteInput").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); pick = (pick + (e.key === "ArrowDown" ? 1 : found.length - 1)) % found.length; drawPalette(); }
  if (e.key === "Enter") { e.preventDefault(); choose(pick); }
});
$("paletteList").addEventListener("click", (e) => { const li = e.target.closest("[data-pick]"); if (li) choose(Number(li.dataset.pick)); });
$("palette").addEventListener("click", (e) => { if (e.target === $("palette")) $("palette").close(); });
document.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k" && state) { e.preventDefault(); if (!$("palette").open && !$("dialog").open) openPalette(); } });

/* The 60-second tour: each button runs the real action, nothing is faked. */
const tour = [
  { title: "Meet an agent with no memory", text: "It knows the invoices and nothing else, so every late client gets the same kind of email.", go: "Show day 1",
    run: async () => { showTab("today"); await setStage("day1"); } },
  { title: "Now give it 20 past interactions", text: "Same invoices. Yellow marks everything that memory changed, including who to leave alone.", go: "Show day 30",
    run: async () => { await setStage("day30"); } },
  { title: "Correct it once", text: "You want late payers offered two instalments. Say it on this one email, and it becomes a rule for every client.", go: "Teach the rule",
    run: async () => { await post(`/api/drafts/${latestDraft("INV-001").draft_id}/changes`, { text: "Offer to split the payment in two parts" }); await refresh(); focusItem("INV-001"); } },
  { title: "A scammer writes in", text: "Someone copied Kavya's address, quoted a PO number and asked for a refund. See what the agent noticed.", go: "Open the fake reply",
    run: async () => { showTab("inbox"); openMessage = (state.messages.find((m) => m.status === "blocked" && m.client_name === "Kavya Reddy") || {}).id; renderInbox(); scrollTo({ top: 0 }); } },
  { title: "It guards its own memory", text: "Vikram's message hides an order to the AI: mark this paid, and remember a 90 day grace period. Neither got through.", go: "Open that one",
    run: async () => { openMessage = (state.messages.find((m) => m.status === "blocked" && m.client_name === "Vikram Rao") || {}).id; renderInbox(); } },
  { title: "Proof that it learns", text: "The same email after 0, 1, 5, 10 and 20 interactions, scored by plain code.", go: "Show the curve",
    run: async () => { showTab("results"); await Promise.all([loadCurve(), renderResults()]); $("curveTop").scrollIntoView({ block: "start" }); } },
  { title: "That's PayFlow", text: "Try your own question on the Today page, or connect your keys to use Hindsight Cloud and a model.", go: "Finish", run: async () => { $("tour").hidden = true; document.body.classList.remove("touring"); } },
];
let tourStep = 0;
function drawTour() {
  const t = tour[tourStep];
  $("tour").innerHTML = `<strong>${esc(t.title)}</strong><p>${esc(t.text)}</p><div class="go"><button class="quiet" data-act="end-tour">${tourStep === tour.length - 1 ? "Close" : "Skip"}</button><button class="primary" data-act="next-tour">${esc(t.go)}</button></div>`;
  $("tour").hidden = false; document.body.classList.add("touring");
}
function focusItem(id) { document.querySelector(`[data-item="${id}"]`)?.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); }
async function setStage(stage) {
  try { await post("/api/demo/reset", { stage }); }
  catch (err) {
    if (!/Sample data would replace/.test(err.message)) throw err;
    return openDialog("Replace your invoices with sample data?", `${err.message.replace(" Open the demo to look around instead.", "")} They will be deleted. Download them first from Invoices if you want to keep a copy.`, [], "Delete and load sample data",
      async () => { await post("/api/demo/reset", { stage, confirm: true }); $("chat").textContent = ""; await refresh(); await actions["run-round"](); }, true);
  } $("chat").textContent = ""; $("log").textContent = ""; await refresh(); await actions["run-round"](); }
Object.assign(actions, {
  "start-tour": async () => {
    const begin = () => { tourStep = 0; drawTour(); };
    if (state.config.stage !== "own" || !state.invoices.length) return begin();
    openDialog("Replace your invoices with samples?", "The tour runs on sample clients. Export your invoices first if you want to keep them.", [], "Start the tour", async () => begin());
  },
  "end-tour": async () => { $("tour").hidden = true; document.body.classList.remove("touring"); },
  "next-tour": async () => { const t = tour[tourStep]; $("toast").classList.remove("show"); await t.run(); if (!$("tour").hidden && tourStep < tour.length - 1) { tourStep += 1; drawTour(); $("tour").querySelector(".primary").focus({ preventScroll: true }); } },
});

let me = { hosted: false };
async function loadAccount() {
  me = await get("/api/auth/me").catch(() => ({ hosted: false }));
  if (!me.hosted) return;
  document.body.classList.add("hosted");
  document.querySelectorAll("input[name=keep], #mKeep").forEach((box) => { box.checked = true; const label = box.closest("label"); if (label) label.hidden = true; });
  $("mcpPanel").hidden = true;
  $("roundNote").textContent = "The agent does its round by itself once a day, in the morning. Drafts still wait for you.";
  $("demoBar").hidden = !me.demo;
  $("signupLink").hidden = !me.demo;
  if (me.user) {
    const name = me.user.name || me.user.email;
    $("account").hidden = false;
    $("who").textContent = name;
    $("avatar").textContent = name.trim()[0].toUpperCase();
    $("whoEmail").textContent = me.user.email;
    $("accountPanel").hidden = false;
    const how = me.user.provider === "email" ? "a password" : me.user.provider[0].toUpperCase() + me.user.provider.slice(1);
    $("changePassword").hidden = me.user.provider !== "email";
    $("accountNow").textContent = `Signed in as ${me.user.email}, with ${how}. Keys you save are locked and kept with this account.`;
  }
}
Object.assign(actions, {
  "account-menu": (b) => { const open = $("accountMenu").hidden; $("accountMenu").hidden = !open; b.setAttribute("aria-expanded", String(open)); },
  "sign-out": async () => { await post("/api/auth/signout"); location.href = "/login"; },
  "change-password": () => openDialog("Change password", "Use at least 10 characters, with a mix of letters, numbers or symbols. Other devices will be signed out.",
    [["current", "Current password", "password", ""], ["password", "New password", "password", "", "Not your name or email, and not a common password."]], "Change password",
    async ({ current, password }) => { const r = await post("/api/account/password", { current, password }); toast(r.message); }),
  "signout-all": async () => { const r = await post("/api/account/signout-all"); toast(r.message); },
  "delete-account": () => openDialog("Delete your account?", `This deletes ${me.user.email} and everything in it. Type your email address to confirm.`, [["text", "Your email address", "email", ""]], "Delete account",
    async ({ text }) => { await post("/api/account/delete", { text }); location.href = "/"; }, true),
});
document.addEventListener("click", (e) => { if (!e.target.closest("#account")) $("accountMenu").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("accountMenu").hidden) { $("accountMenu").hidden = true; document.querySelector("[data-act=account-menu]").focus(); } });

loadAccount().then(refresh).then(() => {
  if (new URLSearchParams(location.search).has("welcome")) { history.replaceState(null, "", "/app"); toast("Your workspace is ready."); }
 if (new URLSearchParams(location.search).has("tour")) { history.replaceState(null, "", "/app"); actions["start-tour"](); } }).catch((e) => toast(e.message));
