import { api } from "./api.js";
import { health } from "./app.js";
import { bytes, confirmDialog, copyButton, count, h, icon, iconButton, openDialog, toast } from "./dom.js";

const CONFIG = [
  ["Sampling", "Used when a request doesn't set its own values.", [
    ["temperature", "Temperature", "DeepSeek recommends 0.5 to 0.7 for R1 models.", { min: 0, max: 2, step: 0.05 }],
    ["top_p", "Top P", "DeepSeek recommends 0.95.", { min: 0.05, max: 1, step: 0.05 }],
    ["top_k", "Top K", "0 turns it off.", { min: 0, max: 1000, step: 1 }],
    ["min_p", "Min P", "Drops very unlikely words.", { min: 0, max: 1, step: 0.01 }],
    ["repeat_penalty", "Repeat penalty", "1 turns it off.", { min: 0.5, max: 2, step: 0.01 }],
    ["max_tokens", "Longest answer", "In tokens, including the reasoning.", { min: 1, max: 131072, step: 1 }],
  ]],
  ["Limits", "Protects a small CPU from too much work at once.", [
    ["rate_limit_rpm", "Answers per minute", "For each API key.", { min: 1, max: 10000, step: 1 }],
    ["max_queue", "Waiting line", "Requests beyond this are refused.", { min: 0, max: 100, step: 1 }],
    ["request_timeout_s", "Time limit", "Seconds per request, waiting included.", { min: 5, max: 7200, step: 1 }],
  ]],
  ["Loading", "Saving a change here reloads the model.", [
    ["n_ctx", "Context length", "Tokens per chat. More uses more RAM.", { min: 512, max: 1048576, step: 1 }],
    ["n_threads", "CPU threads", "0 detects the best number.", { min: 0, max: 256, step: 1 }],
    ["n_batch", "Batch size", "Tokens read at once.", { min: 32, max: 4096, step: 1 }],
  ]],
];

const ms = (n) => (n == null ? "–" : n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(1)} s`);
const speed = (n) => (n == null ? "–" : n.toFixed(1));
const uptime = (s) => (s < 3600 ? `${Math.floor(s / 60)} min` : s < 86400 ? `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min` : `${Math.floor(s / 86400)} days`);

export function mountAdmin(root) {
  const life = new AbortController();
  const { signal } = life;
  let config = {};
  let busy = false;

  const vitals = h("section", { class: "vitals glass", "aria-label": "Live status" });
  const models = h("div", { class: "models" });
  const keys = h("div", {});
  const recent = h("div", { class: "table-wrap", tabindex: "0" });
  const form = h("form", { class: "config", onsubmit: saveConfig });

  root.replaceChildren(h("main", { class: "admin" },
    h("header", { class: "admin-top" },
      h("a", { class: "button", href: "#" }, icon("back"), "Back to chat"),
      health.badge(signal)),
    h("h1", {}, "Server dashboard"),
    vitals,
    h("section", {}, h("h2", {}, "Models"), models),
    h("section", {}, h("h2", {}, "Configuration"), form),
    h("section", {}, h("div", { class: "section-head" }, h("h2", {}, "API keys"),
      h("button", { type: "button", class: "button", onclick: createKey }, icon("plus"), "New key")), keys),
    h("section", {}, h("h2", {}, "Recent requests"), recent)));
  scrollTo(0, 0);

  async function attempt(action) {
    try { return await action(); } catch (error) { if (!signal.aborted) toast(error.message, "error"); }
  }

  // --- live status -----------------------------------------------------------------------------

  const gauge = (label, percent, detail) => {
    const fill = h("span", { class: `gauge-fill${percent > 90 ? " hot" : ""}` });
    fill.style.width = `${Math.min(100, percent)}%`;
    return h("div", { class: "gauge" }, h("div", { class: "gauge-label" }, h("span", {}, label), h("b", {}, `${Math.round(percent)}%`)),
      h("div", { class: "gauge-track" }, fill), h("small", {}, detail));
  };
  const stat = (label, value, detail) => h("div", { class: "stat" }, h("dt", {}, label), h("dd", {}, value, detail && h("small", {}, detail)));

  function renderStatus(s) {
    const { system, usage, requests, model, server } = s;
    const used = system.memory_total - system.memory_available;
    const label = { ready: model.active?.name ?? "Ready", loading: `Loading ${model.configured}…`, error: "No model loaded", idle: "Starting…" }[model.state];
    vitals.replaceChildren(
      h("div", { class: "vitals-head" },
        h("div", {}, h("p", { class: "vitals-model" }, label),
          h("p", { class: "muted" }, model.active
            ? `${count(model.n_ctx)} token context, ${model.n_threads} CPU threads, up ${uptime(server.uptime_s)}`
            : `Up ${uptime(server.uptime_s)}`)),
        h("div", { class: "now" }, h("b", {}, String(requests.active)), " answering, ", h("b", {}, String(requests.queued)), " waiting")),
      // A rejected change also leaves an error behind; it only matters while nothing is loaded.
      model.state === "error" ? h("p", { class: "field-error", role: "alert" }, model.error ?? "") : "",
      h("div", { class: "gauges" },
        gauge("Memory", (used / system.memory_total) * 100, `${bytes(used)} of ${bytes(system.memory_total)}, this server uses ${bytes(system.process_memory)}`),
        gauge("CPU", system.cpu_percent, `${system.cpu_count} virtual CPUs`)),
      h("dl", { class: "stats" },
        stat("First token", ms(usage.latency.first_token_ms_p50), `95% under ${ms(usage.latency.first_token_ms_p95)}`),
        stat("Tokens per second", speed(usage.latency.tokens_per_second_p50), "typical"),
        stat("Requests, 24 hours", count(usage.last_24h.requests), `${count(usage.last_24h.failures)} failed`),
        stat("Tokens, 24 hours", count(usage.last_24h.prompt_tokens + usage.last_24h.completion_tokens), `${count(usage.last_24h.completion_tokens)} written`),
        stat("Tokens, all time", count(usage.all_time.prompt_tokens + usage.all_time.completion_tokens), `${count(usage.all_time.requests)} requests`)));

    recent.replaceChildren(usage.recent.length ? h("table", {},
      h("thead", {}, h("tr", {}, ["Time", "Model", "Result", "Read", "Written", "First token", "Total", "Tokens/s"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, usage.recent.map((r) => h("tr", {},
        h("td", {}, new Date(r.created_at * 1000).toLocaleTimeString()), h("td", {}, r.model),
        h("td", { class: `outcome ${r.outcome}` }, { stop: "Finished", length: "Length limit", cancelled: "Stopped", timeout: "Timed out", error: "Failed" }[r.outcome] ?? r.outcome),
        h("td", {}, count(r.prompt_tokens)), h("td", {}, count(r.completion_tokens)),
        h("td", {}, ms(r.first_token_ms)), h("td", {}, ms(r.total_ms)), h("td", {}, speed(r.tokens_per_second))))))
      : h("p", { class: "muted" }, "No requests yet."));
  }

  // --- models -----------------------------------------------------------------------------------

  let shownModels = "";
  function renderModels(items, active, memoryTotal) {
    // Skip identical redraws, so the poll never steals focus or closes an open note.
    const snapshot = JSON.stringify([items, active, busy]);
    if (snapshot === shownModels) return;
    shownModels = snapshot;
    models.replaceChildren(...items.map((m) => {
      const d = m.download;
      const tooBig = m.recommended_ram_gb && m.recommended_ram_gb * 1e9 > memoryTotal;
      const downloading = d?.state === "downloading";
      let action;
      if (m.id === active) action = h("span", { class: "tag on" }, "In use");
      else if (m.installed) {
        action = h("button", { type: "button", class: "button", onclick: () => useModel(m) }, "Use this model");
        action.disabled = busy;
      } else if (downloading) {
        const bar = h("span", { class: "gauge-fill" });
        bar.style.width = `${(d.done / d.total) * 100}%`;
        action = h("div", { class: "progress" }, h("div", { class: "gauge-track" }, bar), h("small", {}, `${bytes(d.done)} of ${bytes(d.total)}`));
      } else action = h("button", { type: "button", class: "button", onclick: () => download(m) }, `Download ${bytes(m.size_bytes)}`);

      const censor = m.uncensored === true ? "Uncensored, says its publisher" : m.verified ? "Uncensored status not documented" : "Unverified local file";
      return h("article", { class: "model" },
        h("div", { class: "model-main" }, h("h3", {}, m.name),
          h("p", { class: "muted" }, [m.quantization, m.installed && bytes(m.size_bytes), m.recommended_ram_gb && `needs about ${m.recommended_ram_gb} GB of RAM`].filter(Boolean).join(", ")),
          tooBig && m.id !== active && h("p", { class: "warn" }, `This server has ${bytes(memoryTotal)}, so it probably won't load.`),
          d?.state === "error" && h("p", { class: "field-error" }, `Download failed. ${d.error}`),
          h("details", {}, h("summary", {}, icon("chevron"), censor),
            h("p", {}, m.uncensored_evidence), m.license && h("p", {}, `License: ${m.license}. ${m.license_note ?? ""}`),
            m.repo && h("p", {}, h("a", { href: `https://huggingface.co/${m.repo}`, target: "_blank", rel: "noopener noreferrer" }, m.repo)))),
        action);
    }));
  }

  async function useModel(m) {
    if (!(await confirmDialog("Switch the model?", `${m.name} will replace the current model for everyone. Loading can take a minute.`, "Switch model"))) return;
    busy = true;
    poll();
    await attempt(async () => { fillConfig(await api("/api/config", { method: "POST", body: { active_model: m.id } })); toast(`${m.name} is ready`); });
    busy = false;
    health.check();
    poll();
  }

  const download = (m) => attempt(async () => {
    await api(`/api/models/${encodeURIComponent(m.id)}/download`, { method: "POST" });
    poll();
  });

  // --- configuration -------------------------------------------------------------------------------

  function fillConfig(next) {
    config = next;
    const system = h("textarea", { id: "c-system_prompt", name: "system_prompt", rows: "3", maxlength: "20000", value: config.system_prompt });
    const thinking = h("input", { type: "checkbox", id: "c-thinking", name: "thinking" });
    thinking.checked = config.thinking;
    form.replaceChildren(
      h("fieldset", {}, h("legend", {}, "Behaviour"),
        h("div", { class: "field" }, h("label", { for: "c-system_prompt" }, "Default system prompt"), system,
          h("small", {}, "Used when a chat has no instructions of its own. DeepSeek advises leaving it empty for R1 models.")),
        h("label", { class: "check" }, thinking, "Think before answering")),
      ...CONFIG.map(([title, hint, fields]) => h("fieldset", {}, h("legend", {}, title), h("p", { class: "muted" }, hint),
        h("div", { class: "field-grid" }, fields.map(([name, label, help, attrs]) => h("div", { class: "field" },
          h("label", { for: `c-${name}` }, label),
          h("input", { id: `c-${name}`, name, type: "number", inputmode: "decimal", required: true, ...attrs, step: "any", value: config[name] }),
          h("small", {}, help)))))),
      h("div", { class: "actions" }, h("button", { class: "button primary" }, "Save configuration")));
  }

  async function saveConfig(e) {
    e.preventDefault();
    const changes = {};
    for (const field of form.querySelectorAll("[name]")) {
      const value = field.type === "checkbox" ? field.checked : field.type === "number" ? Number(field.value) : field.value;
      if (value !== config[field.name]) changes[field.name] = value;
    }
    if (!Object.keys(changes).length) return toast("Nothing has changed.");
    const button = form.querySelector("button.primary");
    button.disabled = true;
    button.textContent = "Saving…";
    await attempt(async () => {
      const saved = await api("/api/config", { method: "POST", body: changes });
      fillConfig(saved);
      toast(saved.reloaded ? "Saved, and the model was reloaded" : "Saved");
    });
    button.disabled = false;
    button.textContent = "Save configuration";
    poll();
  }

  // --- API keys ---------------------------------------------------------------------------------------

  async function loadKeys() {
    const { keys: items } = await api("/api/keys");
    const when = (t) => (t ? new Date(t * 1000).toLocaleDateString(undefined, { dateStyle: "medium" }) : "Never");
    keys.replaceChildren(items.length ? h("ul", { class: "keys" }, items.map((k) => h("li", {},
      h("div", {}, h("b", {}, k.name), k.role === "admin" && h("span", { class: "tag" }, "Admin"),
        h("p", { class: "muted" }, h("code", {}, k.key_hint), ` Last used: ${when(k.last_used_at)}`)),
      iconButton("trash", `Delete ${k.name}`, () => deleteKey(k)))))
      : h("p", { class: "muted" }, "No keys yet. Create one for each person or app, so you can remove them one at a time."));
  }

  async function createKey() {
    const made = await openDialog("New API key", (close) => {
      const name = h("input", { id: "k-name", required: true, maxlength: "80", placeholder: "For example: Rafi's phone" });
      const admin = h("input", { type: "checkbox", id: "k-admin" });
      const error = h("p", { class: "field-error", role: "alert" });
      return h("form", { class: "dialog-body", async onsubmit(e) {
        e.preventDefault();
        try {
          close(await api("/api/keys", { method: "POST", body: { name: name.value, role: admin.checked ? "admin" : "user" } }));
        } catch (problem) { error.textContent = problem.message; }
      } },
        h("div", { class: "field" }, h("label", { for: "k-name" }, "Who or what is it for?"), name),
        h("label", { class: "check" }, admin, "Can manage this server"), error,
        h("div", { class: "actions" }, h("button", { class: "button primary" }, "Create key")));
    }, "small");
    if (!made) return;
    attempt(loadKeys);
    await openDialog("Copy this key now", (close) => h("div", { class: "dialog-body" },
      h("p", {}, "It is shown only once. The server keeps just a fingerprint of it."),
      h("div", { class: "secret" }, h("code", {}, made.key), copyButton(() => made.key, "Copy key")),
      h("div", { class: "actions" }, h("button", { type: "button", class: "button primary", onclick: () => close() }, "Done"))), "small");
  }

  async function deleteKey(k) {
    if (await confirmDialog("Delete this key?", `“${k.name}” stops working at once, and its chats are deleted. This can't be undone.`, "Delete key", true)) {
      await attempt(async () => { await api(`/api/keys/${k.id}`, { method: "DELETE" }); await loadKeys(); });
    }
  }

  // --- polling -----------------------------------------------------------------------------------------

  let polling = false;
  async function poll() {
    if (polling || document.hidden) return;
    polling = true;
    try {
      const [status, list] = await Promise.all([api("/api/status", { signal }), api("/api/models", { signal })]);
      renderStatus(status);
      renderModels(list.models, status.model.active?.id, status.system.memory_total);
    } catch { /* the status line already says so */ }
    polling = false;
  }

  attempt(async () => fillConfig(await api("/api/config")));
  attempt(loadKeys);
  poll();
  const timer = setInterval(poll, 3000);
  return () => { life.abort(); clearInterval(timer); };
}
