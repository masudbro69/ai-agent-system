/** Small DOM helpers. Text always goes in as text nodes, never as HTML. */

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (name.startsWith("on")) el.addEventListener(name.slice(2), value);
    else if (name === "class") el.className = value;
    else if (name === "value") el.value = value;
    else el.setAttribute(name, value === true ? "" : value);
  }
  el.append(...children.flat().filter((c) => c != null && c !== false));
  return el;
}

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

export function iconButton(name, label, onclick, extra = {}) {
  return h("button", { type: "button", class: "icon-button", "aria-label": label, title: label, onclick, ...extra },
    icon(name));
}

export function toast(message, kind = "info") {
  const note = h("div", { class: `toast ${kind}` }, message);
  document.getElementById("toasts").append(note);
  setTimeout(() => note.remove(), kind === "error" ? 8000 : 3500);
}

/** Opens a modal <dialog>. `build` receives close(value); the promise resolves with that value. */
export function openDialog(title, build, className = "") {
  return new Promise((resolve) => {
    let result;
    const dialog = h("dialog", { class: `glass ${className}`, "aria-label": title });
    const close = (value) => { result = value; dialog.close(); };
    dialog.append(
      h("header", {}, h("h2", {}, title), iconButton("close", "Close", () => close())),
      build(close));
    dialog.addEventListener("close", () => { dialog.remove(); resolve(result); });
    // Only a press that starts on the backdrop closes it, so dragging a text selection out does not.
    dialog.addEventListener("pointerdown", (e) => { if (e.target === dialog) close(); });
    document.body.append(dialog);
    dialog.showModal();
  });
}

export function confirmDialog(title, text, action, danger = false) {
  return openDialog(title, (close) => h("div", { class: "dialog-body" },
    h("p", {}, text),
    h("div", { class: "actions" },
      h("button", { type: "button", class: "button", onclick: () => close(false) }, "Cancel"),
      h("button", { type: "button", class: `button ${danger ? "danger" : "primary"}`, onclick: () => close(true) },
        action))), "small");
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Clipboard API needs HTTPS; a self-hosted server may be opened over plain HTTP.
    const area = h("textarea", { class: "offscreen", value: text });
    (document.querySelector("dialog[open]") ?? document.body).append(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  }
}

export function copyButton(getText, label = "Copy") {
  const button = iconButton("copy", label, async () => {
    if (!(await copyText(getText()))) return toast("Copying is blocked by this browser.", "error");
    button.replaceChildren(icon("check"));
    toast("Copied");
    setTimeout(() => button.replaceChildren(icon("copy")), 1500);
  });
  return button;
}

export const bytes = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`);
export const count = (n) => Number(n).toLocaleString("en");
