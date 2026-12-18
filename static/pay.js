"use strict";
const box = document.getElementById("pay"), url = "/api/pay/" + encodeURIComponent(location.pathname.split("/").pop());
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const day = (iso) => new Date(iso + "T00:00").toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long" });
const iso = (offset) => { const d = new Date(); d.setDate(d.getDate() + offset); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; };
async function call(options) {
  let res;
  try { res = await fetch(url, options); } catch { throw new Error("You seem to be offline. Try again when you're connected."); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "That didn't go through. Try again.");
  return data;
}
async function send(body) {
  const error = box.querySelector(".error"); error.textContent = "";
  box.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  try { const r = await call({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); document.getElementById("answers").innerHTML = `<p class="done" role="status">${esc(r.message)}</p>`; }
  catch (e) { error.textContent = e.message; box.querySelectorAll("button").forEach((b) => { b.disabled = false; }); }
}
function draw(v) {
  document.title = `${v.invoice_id} from ${v.owner}`;
  const when = v.paid ? "Paid, thank you" : v.days_overdue ? `<span class="late">Was due on ${esc(day(v.due_date))}</span>` : v.due_date ? `Due on ${esc(day(v.due_date))}` : "";
  const note = { paid: "This invoice is paid. Nothing more to do.", checking: "You told us it's paid. We're checking our bank.", problem: "You told us about a problem. Reminders are paused while we look into it." }[v.status];
  box.innerHTML = `<h1>Invoice from ${esc(v.owner)}</h1><p class="soft">${esc(v.service)}, ${esc(v.invoice_id)}</p>
    <p class="amount">₹${Number(v.amount).toLocaleString("en-IN", { maximumFractionDigits: 2 })}</p><p class="soft">${when}</p>
    ${note ? `<p class="done">${note}</p>` : ""}
    ${v.paid ? "" : `${v.upi_link ? `<div class="upi"><img src="${esc(v.qr)}" alt="UPI QR code for this invoice" width="148" height="148"><div><b>Scan to pay by UPI</b><p class="soft">The amount and invoice number are filled in. Check that the name is ${esc(v.owner)} before you pay.</p></div></div>
    <a class="button phone" href="${esc(v.upi_link)}">Pay in a UPI app</a>` : `<p class="soft">${esc(v.owner)} hasn't added UPI details yet. Pay the way you usually do, then tell us below.</p>`}
    <div id="answers"><h2>${v.promise_date ? `You chose ${esc(day(v.promise_date))}. Need to change it?` : "Can't pay right now? Tell us here"}</h2>
      <div class="choices"><button data-show="promise">I'll pay on another day</button><button data-send="paid">I've already paid</button><button data-show="problem">There's a problem</button></div>
      <form data-form="promise" hidden><label for="when">When will you pay?</label><input id="when" type="date" min="${iso(0)}" max="${iso(60)}" value="${iso(2)}"><button class="primary">Confirm this date</button></form>
      <form data-form="problem" hidden><label for="what">What's wrong?</label><textarea id="what" rows="3" maxlength="600"></textarea><button class="primary">Send to ${esc(v.owner)}</button></form>
      <p class="error" role="alert"></p></div>`}`;
}
box.addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.send) send({ action: b.dataset.send });
  if (b.dataset.show) box.querySelectorAll("form").forEach((f) => { f.hidden = f.dataset.form !== b.dataset.show; if (!f.hidden) f.querySelector("input, textarea").focus(); });
});
box.addEventListener("submit", (e) => { e.preventDefault(); const kind = e.target.dataset.form; send(kind === "promise" ? { action: kind, date: document.getElementById("when").value } : { action: kind, note: document.getElementById("what").value }); });
call().then(draw).catch((e) => { box.innerHTML = `<h1>This invoice can't be shown</h1><p class="soft">${esc(e.message)}</p>`; });
