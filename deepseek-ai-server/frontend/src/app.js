import { api, session } from "./api.js";
import { mountAdmin } from "./admin.js";
import { mountChat } from "./chat.js";
import { h, toast } from "./dom.js";

const root = document.getElementById("root");
let unmount = () => {};

const HEALTH = {
  ready: ["ok", "Connected, model ready"],
  loading: ["wait", "Connected, model loading"],
  idle: ["wait", "Connected, model loading"],
  error: ["bad", "Connected, but no model is loaded"],
  offline: ["bad", "Server unreachable, retrying"],
};

/** Connection status, shared by every screen. */
export const health = Object.assign(new EventTarget(), {
  state: "loading",
  async check() {
    let state = "offline";
    try {
      const response = await fetch("/health", { cache: "no-store" });
      state = (await response.json()).model ?? "offline"; // 503 still carries a body
    } catch { /* offline */ }
    if (state !== this.state) {
      this.state = state;
      this.dispatchEvent(new Event("change"));
    }
  },
  /** A live status line. */
  badge(signal) {
    const text = h("span", {});
    const dot = h("span", { class: "dot" });
    const show = () => {
      const [kind, label] = HEALTH[this.state] ?? HEALTH.offline;
      dot.className = `dot ${kind}`;
      text.textContent = label;
    };
    show();
    this.addEventListener("change", show, { signal });
    return h("div", { class: "health", role: "status" }, dot, text);
  },
});

function signIn(message = "") {
  unmount();
  const controller = new AbortController();
  unmount = () => controller.abort();
  const error = h("p", { class: "field-error", role: "alert" }, message);
  const input = h("input", { id: "key", type: "password", required: true, autocomplete: "current-password",
    spellcheck: "false", placeholder: "sk-…" });
  const remember = h("input", { type: "checkbox", id: "remember" });
  const button = h("button", { class: "button primary" }, "Sign in");
  root.replaceChildren(h("main", { class: "sign-in" },
    h("form", {
      class: "glass",
      async onsubmit(e) {
        e.preventDefault();
        button.disabled = true;
        error.textContent = "";
        session.clear();
        session.save(input.value.trim(), remember.checked);
        try {
          await start();
        } catch (problem) {
          session.clear();
          error.textContent = problem.status === 401 ? "That key was not accepted." : problem.message;
          button.disabled = false;
          input.select();
        }
      },
    },
      h("img", { src: "/public/favicon.svg", alt: "", width: "44", height: "44" }),
      h("h1", {}, "Your DeepSeek server"),
      h("p", { class: "muted" }, "Sign in with an API key. The person who runs this server can create one for you."),
      h("label", { for: "key" }, "API key"), input, error,
      h("label", { class: "check" }, remember, "Remember on this device"),
      button, health.badge(controller.signal))));
  input.focus();
}

async function start() {
  const me = await api("/api/me");
  const route = () => {
    unmount();
    const admin = location.hash === "#admin" && me.role === "admin";
    unmount = (admin ? mountAdmin : mountChat)(root, me);
  };
  onhashchange = route;
  route();
}

export function signOut() {
  session.clear();
  onhashchange = null;
  signIn();
}

addEventListener("signed-out", () => {
  if (!session.key || root.querySelector(".sign-in")) return;
  session.clear();
  onhashchange = null;
  signIn("Your key no longer works. Sign in again.");
});

setInterval(() => { if (!document.hidden) health.check(); }, 10_000);
addEventListener("focus", () => health.check());
health.check();

if (session.key) {
  start().catch((error) => {
    if (error.status === 401) return;
    signIn(error.message);
    toast(error.message, "error");
  });
} else {
  signIn();
}
