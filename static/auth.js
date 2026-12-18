const $ = (id) => document.getElementById(id);
const form = $("form");
const kind = form.dataset.kind;
const problems = {
  google: "Sign-in with Google isn't available right now. Use your email instead.",
  microsoft: "Sign-in with Microsoft isn't available right now. Use your email instead.",
  expired: "That sign-in took too long or was opened in another tab. Try again.",
};

const fromLink = new URLSearchParams(location.search).get("error");
if (fromLink) $("error").textContent = problems[fromLink] || problems.expired;

fetch("/api/auth/me").then((r) => r.json()).then((me) => {
  if (me.user) location.replace("/app");
  const any = Object.entries(me.providers || {}).filter(([, on]) => on);
  any.forEach(([name]) => { $(name).hidden = false; });
  $("providers").hidden = !any.length;
}).catch(() => {});

document.querySelector("[data-show]").addEventListener("click", (e) => {
  const input = $("password");
  const showing = input.type === "text";
  input.type = showing ? "password" : "text";
  e.currentTarget.textContent = showing ? "Show" : "Hide";
});

function problem(text, field) {
  $("error").textContent = text;
  if (field) { $(field).setAttribute("aria-invalid", "true"); $(field).focus(); }
}

form.addEventListener("input", (e) => { e.target.removeAttribute("aria-invalid"); $("error").textContent = ""; });

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(form));
  data.email = (data.email || "").trim();
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]{2,}$/.test(data.email)) return problem("Enter a valid email address.", "email");
  if (!data.password) return problem("Enter your password.", "password");
  if (kind === "signup" && data.password.length < 8) return problem("Use a password of at least 8 characters.", "password");
  const button = $("submit");
  button.disabled = true;
  button.textContent = kind === "signup" ? "Creating your account…" : "Signing in…";
  try {
    const res = await fetch(`/api/auth/${kind}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
    if (res.ok) { location.replace(kind === "signup" ? "/app?welcome=1" : "/app"); return; }
    const { detail } = await res.json().catch(() => ({}));
    problem(typeof detail === "string" ? detail : "Check the details and try again.");
  } catch {
    problem("PayFlow isn't responding. Check your connection and try again.");
  }
  button.disabled = false;
  button.textContent = kind === "signup" ? "Create account" : "Sign in";
});
