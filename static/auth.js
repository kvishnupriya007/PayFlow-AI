const $ = (id) => document.getElementById(id);
const form = $("form"), codeForm = $("codeForm");
const kind = form.dataset.kind; // signin, signup or forgot
const problems = {
  google: "Sign-in with Google isn't available right now. Use your email instead.",
  microsoft: "Sign-in with Microsoft isn't available right now. Use your email instead.",
  expired: "That sign-in took too long or was opened in another tab. Try again.",
};
let email = "", purpose = kind === "forgot" ? "reset" : "verify", waitTimer = 0;

const fromLink = new URLSearchParams(location.search).get("error");
if (fromLink) $("error").textContent = problems[fromLink] || problems.expired;

fetch("/api/auth/me").then((r) => r.json()).then((me) => {
  if (me.user) location.replace("/app");
  const any = Object.entries(me.providers || {}).filter(([, on]) => on);
  any.forEach(([name]) => { if ($(name)) $(name).hidden = false; });
  if ($("providers")) $("providers").hidden = !any.length;
  if (kind === "forgot" && me.hosted && !me.mail) {
    $("lead").textContent = "Password reset by email isn't set up on this PayFlow yet. If you signed up with Google, sign in with Google.";
    $("submit").disabled = true;
  }
}).catch(() => {});

document.querySelectorAll("[data-show]").forEach((button) => button.addEventListener("click", () => {
  const input = $(button.dataset.show || "password"), showing = input.type === "text";
  input.type = showing ? "password" : "text";
  button.textContent = showing ? "Show" : "Hide";
}));

/* Password strength, the same rules the server applies */
const COMMON = ["password", "12345678", "qwerty", "iloveyou", "admin", "welcome", "letmein", "abc123", "payflow", "invoice", "india123"];
function strength(pw, who = "") {
  if (!pw) return [0, "At least 10 characters, with a mix of letters, numbers or symbols."];
  const low = pw.toLowerCase(), kinds = [/[a-z]/, /[A-Z]/, /[0-9]/, /[^A-Za-z0-9]/].filter((r) => r.test(pw)).length;
  if (pw.length < 10) return [1, `${10 - pw.length} more ${pw.length === 9 ? "character" : "characters"} needed.`];
  if (COMMON.some((c) => low.includes(c)) || new Set(low).size < 5) return [1, "Too common. Choose something less guessable."];
  const parts = who.toLowerCase().split(/[@\s.]+/).filter((p) => p.length >= 4);
  if (parts.some((p) => low.includes(p))) return [1, "Don't use your name or email address."];
  if (kinds < 3 && pw.length < 16) return [2, "Add upper case letters, numbers or symbols, or make it 16 characters or more."];
  return pw.length >= 14 && kinds >= 3 ? [4, "Strong password."] : [3, "Good password."];
}
function meter(input, bar, hint, who) {
  const draw = () => {
    const [score, text] = strength(input.value, who());
    bar.dataset.score = score; hint.textContent = text;
  };
  input.addEventListener("input", draw);
  return () => strength(input.value, who())[0] >= 3;
}
const strongEnough = $("meter") ? meter($("password"), $("meter"), $("pwHint"), () => `${$("email").value} ${$("name") ? $("name").value : ""}`) : () => true;
const newStrong = meter($("newPassword"), $("newMeter"), $("newHint"), () => email);

function problem(where, text, field) {
  $(where).textContent = text;
  if (field) { $(field).setAttribute("aria-invalid", "true"); $(field).focus(); }
}
[form, codeForm].forEach((f) => f.addEventListener("input", (e) => { e.target.removeAttribute("aria-invalid"); $("error").textContent = ""; $("codeError").textContent = ""; }));

async function call(path, data) {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
  const body = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, body };
}
function busy(button, on, text) { button.disabled = on; if (text) button.textContent = text; }

function showCode(intro) {
  form.hidden = true; codeForm.hidden = false;
  if ($("providers")) $("providers").hidden = true;
  if ($("switchLine")) $("switchLine").hidden = true;
  $("codeIntro").textContent = intro;
  document.querySelector("h1").textContent = purpose === "reset" ? "Choose a new password" : "Check your email";
  const sub = document.querySelector(".box > .sub"); if (sub) sub.hidden = true;
  $("newPwField").hidden = purpose !== "reset";
  $("codeSubmit").textContent = purpose === "reset" ? "Set new password" : "Confirm email";
  wait(45); $("code").focus();
}
function wait(seconds) {
  clearInterval(waitTimer); $("resend").disabled = true;
  const tick = () => { $("resendWait").textContent = seconds > 0 ? `in ${seconds}s` : ""; if (seconds-- <= 0) { clearInterval(waitTimer); $("resend").disabled = false; } };
  tick(); waitTimer = setInterval(tick, 1000);
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(form));
  data.email = (data.email || "").trim();
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]{2,}$/.test(data.email)) return problem("error", "Enter a valid email address.", "email");
  if (kind !== "forgot" && !data.password) return problem("error", "Enter your password.", "password");
  if (kind === "signup" && !strongEnough()) return problem("error", $("pwHint").textContent, "password");
  const button = $("submit"), label = button.textContent;
  busy(button, true, { signup: "Creating your account…", signin: "Signing in…", forgot: "Sending code…" }[kind]);
  try {
    const path = { signup: "/api/auth/signup", signin: "/api/auth/signin", forgot: "/api/auth/forgot" }[kind];
    const { ok, body } = await call(path, data);
    email = body.email || data.email.toLowerCase();
    if (body.verify) { purpose = "verify"; showCode(`We sent a 6-digit code to ${email}. Enter it to confirm your email.`); }
    else if (ok && kind === "forgot") { purpose = "reset"; showCode(`If there's an account for ${email}, a 6-digit code is on its way. Enter it with your new password.`); }
    else if (ok) { location.replace(kind === "signup" ? "/app?welcome=1" : "/app"); return; }
    else problem("error", typeof body.detail === "string" ? body.detail : "Check the details and try again.");
  } catch {
    problem("error", "PayFlow isn't responding. Check your connection and try again.");
  }
  busy(button, false, label);
});

codeForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const code = $("code").value.replace(/\D/g, "");
  if (code.length !== 6) return problem("codeError", "Enter the 6 digits from the email.", "code");
  if (purpose === "reset" && !newStrong()) return problem("codeError", $("newHint").textContent, "newPassword");
  const button = $("codeSubmit"), label = button.textContent;
  busy(button, true, "Checking…");
  try {
    const { ok, body } = purpose === "reset"
      ? await call("/api/auth/reset", { email, code, password: $("newPassword").value })
      : await call("/api/auth/verify", { email, code });
    if (ok) { location.replace(kind === "signup" ? "/app?welcome=1" : "/app"); return; }
    problem("codeError", typeof body.detail === "string" ? body.detail : "That didn't work. Try again.", "code");
  } catch {
    problem("codeError", "PayFlow isn't responding. Check your connection and try again.");
  }
  busy(button, false, label);
});
$("code").addEventListener("input", () => { $("code").value = $("code").value.replace(/\D/g, "").slice(0, 6); });

$("resend").addEventListener("click", async () => {
  const { ok, body } = await call("/api/auth/resend", { email, purpose });
  if (ok) { $("codeError").textContent = ""; $("codeIntro").textContent = `A new code is on its way to ${email}.`; wait(45); }
  else problem("codeError", typeof body.detail === "string" ? body.detail : "Couldn't send a new code. Try again soon.");
});
