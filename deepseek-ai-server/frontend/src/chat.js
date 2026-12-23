import { api, streamChat } from "./api.js";
import { health, signOut } from "./app.js";
import { confirmDialog, copyButton, count, h, icon, iconButton, openDialog, toast } from "./dom.js";
import { renderMarkdown } from "./markdown.js";

const OPTIONS = "deepseek.options";
const LAST = "deepseek.last";
const readOptions = () => { try { return JSON.parse(localStorage.getItem(OPTIONS)) ?? {}; } catch { return {}; } };

/** The answer being written. Outlives the screen, so opening another chat does not cancel it. */
let running = null;

export function mountChat(root, me) {
  const life = new AbortController();
  const { signal } = life;
  let conversations = [];
  let conv = blank();
  let status = null;
  let view = null; // the live view of `running`, when its chat is on screen

  // --- layout -------------------------------------------------------------------------------

  const list = h("nav", { class: "history", "aria-label": "Chats" });
  const sidebar = h("aside", { class: "sidebar glass", id: "sidebar" },
    h("div", { class: "brand" }, h("img", { src: "/public/favicon.svg", alt: "", width: "28", height: "28" }),
      h("span", {}, "DeepSeek server"),
      iconButton("close", "Close menu", () => drawer(false), { class: "icon-button drawer-only" })),
    h("button", { type: "button", class: "button new-chat", onclick: () => open(null) }, icon("plus"), "New chat"),
    list,
    h("footer", {},
      health.badge(signal),
      h("div", { class: "account" }, h("span", { class: "muted" }, me.name),
        me.role === "admin" && h("a", { class: "icon-button", href: "#admin", "aria-label": "Server dashboard",
          title: "Server dashboard" }, icon("gauge")),
        iconButton("exit", "Sign out", () => { running?.stop(); signOut(); }))));
  const scrim = h("div", { class: "scrim", onclick: () => drawer(false) });
  const picker = h("select", { class: "model-picker", "aria-label": "Model", onchange: switchModel });
  const thread = h("div", { class: "thread" });
  const scroller = h("div", { class: "scroller" }, thread);
  const input = h("textarea", { rows: "1", placeholder: "Ask anything", "aria-label": "Message", maxlength: "100000",
    oninput: resize, onkeydown: onKey, enterkeyhint: "enter" });
  const send = h("button", { type: "submit", class: "send", "aria-label": "Send", title: "Send" }, icon("up"));
  const note = h("p", { class: "note" });
  const meter = h("span", { class: "meter-fill" });
  const composer = h("form", { class: "composer glass", onsubmit },
    input, h("div", { class: "composer-bar" },
      h("button", { type: "button", class: "chip", onclick: editOptions }, icon("sliders"), "Chat settings"), send));
  const menu = iconButton("menu", "Open menu", () => drawer(true),
    { class: "icon-button drawer-only", "aria-controls": "sidebar", "aria-expanded": "false" });

  root.replaceChildren(h("div", { class: "app" }, sidebar, scrim,
    h("main", { class: "chat" },
      h("header", { class: "topbar" }, menu, picker,
        iconButton("plus", "New chat", () => open(null), { class: "icon-button drawer-only" })),
      scroller,
      h("div", { class: "dock" }, composer,
        h("div", { class: "under" }, h("span", { class: "meter", "aria-hidden": "true" }, meter), note)))));

  function drawer(show) {
    document.body.classList.toggle("drawer-open", show);
    menu.setAttribute("aria-expanded", String(show));
    if (show) sidebar.querySelector("button").focus();
  }
  addEventListener("keydown", (e) => { if (e.key === "Escape") drawer(false); }, { signal });

  // --- data ---------------------------------------------------------------------------------

  function blank() { return { id: null, title: "", system_prompt: "", messages: [] }; }

  async function loadList() {
    ({ conversations } = await api("/api/conversations"));
    renderList();
  }

  function renderList() {
    if (!conversations.length) {
      list.replaceChildren(h("p", { class: "muted empty" }, "Your chats will be listed here."));
      return;
    }
    const today = new Date().toDateString();
    const groups = Map.groupBy(conversations, (c) => {
      const date = new Date(c.updated_at * 1000);
      if (date.toDateString() === today) return "Today";
      return Date.now() - date < 7 * 864e5 ? "This week" : "Older";
    });
    list.replaceChildren(...[...groups].flatMap(([label, items]) => [
      h("h2", {}, label),
      h("ul", {}, items.map((c) => h("li", { class: c.id === conv.id ? "current" : "" },
        h("button", { type: "button", class: "title", "aria-current": c.id === conv.id ? "true" : null,
          onclick: () => open(c.id) }, c.title),
        iconButton("edit", `Rename ${c.title}`, () => rename(c)),
        iconButton("trash", `Delete ${c.title}`, () => remove(c))))),
    ]));
  }

  async function open(id) {
    drawer(false);
    try {
      conv = !id ? blank() : running?.conv.id === id ? running.conv : await api(`/api/conversations/${id}`);
      if (id) sessionStorage.setItem(LAST, id); else sessionStorage.removeItem(LAST);
    } catch (error) {
      sessionStorage.removeItem(LAST);
      conv = blank();
      if (error.status !== 404) toast(error.message, "error");
    }
    if (signal.aborted) return;
    renderList();
    renderThread();
    if (matchMedia("(pointer: fine)").matches) input.focus();
  }

  async function rename(c) {
    const title = await openDialog("Rename chat", (close) => {
      const field = h("input", { value: c.title, maxlength: "200", required: true, "aria-label": "Name" });
      return h("form", { class: "dialog-body", onsubmit: (e) => { e.preventDefault(); close(field.value.trim()); } },
        field, h("div", { class: "actions" }, h("button", { class: "button primary" }, "Rename")));
    }, "small");
    if (!title) return;
    await attempt(async () => {
      await api(`/api/conversations/${c.id}`, { method: "PATCH", body: { title } });
      await loadList();
    });
  }

  async function remove(c) {
    if (!(await confirmDialog("Delete this chat?", `“${c.title}” will be deleted from the server. This can't be undone.`,
      "Delete chat", true))) return;
    await attempt(async () => {
      if (running?.conv.id === c.id) running.stop();
      await api(`/api/conversations/${c.id}`, { method: "DELETE" });
      if (conv.id === c.id) await open(null);
      await loadList();
    });
  }

  async function attempt(action) {
    try { await action(); } catch (error) { toast(error.message, "error"); }
  }

  // --- model and status -------------------------------------------------------------------------

  async function refreshStatus() {
    try {
      const [models, latest] = await Promise.all([api("/v1/models"), api("/api/status")]);
      status = latest;
      const active = latest.model.active?.id;
      picker.replaceChildren(...models.data.map((m) => {
        const option = h("option", { value: m.id }, m.details.name);
        option.disabled = me.role !== "admin" && m.id !== active;
        return option;
      }));
      if (active) picker.value = active;
      else picker.prepend(h("option", { selected: true, disabled: true }, "No model loaded"));
      picker.disabled = !models.data.length;
      if (!conv.messages.length) renderThread();
      showNote();
    } catch { /* the status line already says so */ }
  }

  async function switchModel() {
    const wanted = picker.value;
    const name = picker.selectedOptions[0].textContent;
    const go = await confirmDialog("Switch the model?",
      `${name} will replace the current model for everyone who uses this server. Loading can take a minute.`, "Switch model");
    if (go) {
      picker.disabled = true;
      note.textContent = `Loading ${name}…`;
      await attempt(async () => {
        await api("/api/config", { method: "POST", body: { active_model: wanted } });
        toast(`${name} is ready`);
      });
      picker.disabled = false;
    }
    health.check();
    refreshStatus();
  }

  function showNote() {
    const last = conv.messages.findLast((m) => m.role === "assistant" && m.meta?.context);
    const size = status?.model.n_ctx;
    const used = last?.meta.context ?? 0;
    meter.style.width = size ? `${Math.min(100, (used / size) * 100)}%` : "0";
    if (last?.meta.dropped) note.textContent = "The oldest messages no longer fit, so the model can't see them.";
    else if (used && size) note.textContent = `${count(used)} of ${count(size)} tokens of memory used in this chat.`;
    else note.textContent = "Answers can be wrong. Check anything that matters.";
  }

  // --- messages ---------------------------------------------------------------------------------

  const atBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  const toBottom = () => { scroller.scrollTop = scroller.scrollHeight; };

  function welcome() {
    const model = status?.model.active;
    const lines = [];
    if (model) {
      lines.push(`${model.name} runs on this server, with ${count(status.model.n_ctx)} tokens of memory per chat.`);
      if (model.uncensored) lines.push("Its publisher describes it as uncensored: most refusals were removed. That does not make it more accurate.");
      if (!model.verified) lines.push("This model file is not in the verified list, so its origin and behaviour are unknown.");
    } else if (status) {
      lines.push(me.role === "admin" ? "No model is loaded. Open the server dashboard to download or choose one."
        : "No model is loaded yet. Ask the person who runs this server.");
    }
    return h("div", { class: "welcome" }, h("h1", {}, "What do you want to ask?"), lines.map((l) => h("p", {}, l)),
      me.role === "admin" && status && !model && h("a", { class: "button primary", href: "#admin" }, "Open dashboard"));
  }

  function renderThread() {
    view = null;
    const items = conv.messages.map((m) => (m.role === "user" ? userMessage(m) : assistantMessage(m)));
    if (running?.conv === conv) {
      view = assistantMessage(running.message);
      items.push(view);
    } else if (conv.messages.at(-1)?.role === "user") {
      items.push(h("div", { class: "unanswered" }, h("span", {}, conv.problem ?? "This message has no answer yet."),
        h("button", { type: "button", class: "button", onclick: () => answer(conv) }, "Get an answer")));
    }
    thread.replaceChildren(...(items.length ? items : [welcome()]));
    showNote();
    updateSend();
    toBottom();
  }

  function userMessage(m) {
    return h("article", { class: "message user", "aria-label": "You" }, h("div", { class: "bubble" }, m.content));
  }

  function assistantMessage(m) {
    const live = m === running?.message;
    const thought = h("div", { class: "thought" });
    const summary = h("span", {});
    const details = h("details", { class: "reasoning" }, h("summary", {}, icon("chevron"), summary), thought);
    const body = h("div", { class: "markdown" });
    const foot = h("div", { class: "foot" });
    const el = h("article", { class: "message assistant", "aria-label": "DeepSeek" }, details, body, foot);
    let wasThinking = false;

    el.update = () => {
      const thinking = live && running?.message === m && !m.content;
      details.hidden = !m.reasoning;
      if (m.reasoning) thought.textContent = m.reasoning.trim();
      summary.textContent = thinking ? "Thinking…" : "Reasoning";
      if (thinking && m.reasoning && !wasThinking) details.open = wasThinking = true;
      if (!thinking && wasThinking) details.open = wasThinking = false;
      if (m.content) renderMarkdown(body, m.content);
      el.classList.toggle("writing", live && running?.message === m);
      if (live && !m.content) body.replaceChildren();
      if (live && !m.content && !m.reasoning) {
        body.replaceChildren(h("p", { class: "waiting" }, m.queued ? "Waiting for another answer to finish…" : "Reading your message…"));
      }
    };
    el.update();
    if (!live) {
      const meta = m.meta ?? {};
      const facts = [
        meta.outcome === "stopped" && "Stopped",
        meta.outcome === "length" && "Cut off at the length limit",
        meta.outcome === "error" && "Interrupted",
        meta.tokens && `${count(meta.tokens)} tokens`,
        meta.speed && `${meta.speed.toFixed(1)} per second`,
      ].filter(Boolean);
      if (!m.content) body.replaceChildren(h("p", { class: "muted" }, meta.outcome === "length"
        ? "The model used its whole answer length on reasoning. Raise the limit in Chat settings, or turn thinking off."
        : "No answer was written."));
      foot.append(copyButton(() => m.content, "Copy answer"));
      if (m === conv.messages.at(-1)) foot.append(iconButton("retry", "Write a new answer", () => regenerate(m)));
      foot.append(h("span", { class: "facts" }, facts.join(" · ")));
    }
    return el;
  }

  // --- sending ----------------------------------------------------------------------------------

  const touch = matchMedia("(pointer: coarse)");
  function onKey(e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !touch.matches) {
      e.preventDefault();
      if (!running) composer.requestSubmit();
    }
  }
  function resize() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, innerHeight * 0.35)}px`;
    updateSend();
  }
  function updateSend() {
    const here = running?.conv === conv;
    const label = here ? "Stop" : "Send";
    send.replaceChildren(icon(here ? "stop" : "up"));
    send.setAttribute("aria-label", label);
    send.title = running && !here ? "Another chat is still being answered" : label;
    send.disabled = !here && (Boolean(running) || !input.value.trim());
    send.classList.toggle("stop", here);
  }

  async function onsubmit(e) {
    e.preventDefault();
    if (running) { if (running.conv === conv) running.stop(); return; }
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    resize();
    const target = conv;
    try {
      if (!target.id) {
        const title = text.replace(/\s+/g, " ").slice(0, 60);
        const made = await api("/api/conversations", { method: "POST", body: { title, system_prompt: target.system_prompt } });
        Object.assign(target, { id: made.id, title: made.title });
        sessionStorage.setItem(LAST, made.id);
      }
      target.messages.push(await api(`/api/conversations/${target.id}/messages`, { method: "POST", body: { role: "user", content: text } }));
    } catch (error) {
      if (!input.value) input.value = text; // never lose what was typed
      resize();
      toast(error.message, "error");
      return;
    }
    answer(target);
  }

  async function regenerate(message) {
    if (running) return toast("Wait for the current answer to finish.");
    const target = conv;
    await attempt(async () => {
      await api(`/api/conversations/${target.id}/messages/${message.id}`, { method: "DELETE" });
      target.messages.splice(target.messages.indexOf(message));
      answer(target);
    });
  }

  async function answer(target) {
    const controller = new AbortController();
    const message = { role: "assistant", content: "", reasoning: "", meta: {}, queued: (status?.requests.active ?? 0) > 0 };
    delete target.problem;
    const job = running = { conv: target, message, stop: () => controller.abort(), refresh: () => {} };
    attach();
    if (conv === target) renderThread();
    loadList().catch(() => {});

    const options = readOptions();
    const body = {
      messages: [
        ...(target.system_prompt ? [{ role: "system", content: target.system_prompt }] : []),
        ...target.messages.filter((m) => m.content).map(({ role, content }) => ({ role, content })),
      ],
      truncation: "auto",
      ...(options.thinking != null && { reasoning_effort: options.thinking ? "medium" : "none" }),
      ...(options.temperature != null && { temperature: options.temperature }),
      ...(options.top_p != null && { top_p: options.top_p }),
      ...(options.max_tokens != null && { max_tokens: options.max_tokens }),
    };
    let problem = null;
    let timer = 0;
    const draw = () => { timer = 0; job.refresh(); };
    try {
      for await (const chunk of streamChat(body, controller.signal)) {
        const choice = chunk.choices[0];
        message.content += choice?.delta.content ?? "";
        message.reasoning += choice?.delta.reasoning_content ?? "";
        if (choice?.finish_reason) message.meta.outcome = choice.finish_reason;
        if (chunk.usage) {
          message.meta.tokens = chunk.usage.completion_tokens;
          message.meta.context = chunk.usage.total_tokens;
          if (chunk.timings.tokens_per_second) message.meta.speed = chunk.timings.tokens_per_second;
          if (chunk.dropped_messages) message.meta.dropped = chunk.dropped_messages;
        }
        timer ||= setTimeout(draw, 60);
      }
    } catch (error) {
      if (error.name === "AbortError") message.meta.outcome = "stopped";
      else { problem = error.message; message.meta.outcome = "error"; }
    }
    clearTimeout(timer);
    if (message.content || message.reasoning) {
      try {
        const { content, reasoning, meta } = message;
        target.messages.push(await api(`/api/conversations/${target.id}/messages`,
          { method: "POST", body: { role: "assistant", content, reasoning, meta } }));
      } catch (error) {
        // Deleted while it was being written: nothing to keep. Otherwise show it, unsaved.
        if (error.status !== 404) {
          target.messages.push(message);
          problem ??= `This answer was not saved. ${error.message}`;
        }
      }
    } else if (problem) {
      target.problem = problem;
    }
    running = null;
    if (problem) toast(problem, "error");
    job.finish?.();
  }

  /** Point the running answer at this screen. */
  function attach() {
    if (!running) return;
    running.refresh = () => {
      if (!view) return;
      const stick = atBottom();
      view.update();
      if (stick) toBottom();
    };
    running.finish = () => {
      if (signal.aborted) return;
      renderThread();
      refreshStatus();
      loadList().catch(() => {});
    };
  }

  // --- chat settings -------------------------------------------------------------------------------

  function editOptions() {
    const options = readOptions();
    const defaults = status?.defaults ?? {};
    const target = conv;
    const system = h("textarea", { id: "o-system", rows: "4", maxlength: "20000", value: target.system_prompt,
      placeholder: "For example: answer in Bangla, in short sentences." });
    const number = (id, label, hint, attrs) => {
      const field = h("input", { id: `o-${id}`, type: "number", inputmode: "decimal", placeholder: `${defaults[id] ?? ""}`,
        value: options[id] ?? "", ...attrs });
      return [field, h("div", { class: "field" }, h("label", { for: `o-${id}` }, label), field, h("small", {}, hint))];
    };
    const [temperature, temperatureField] = number("temperature", "Temperature", "Lower is steadier, higher is more varied.", { min: 0, max: 2, step: 0.05 });
    const [topP, topPField] = number("top_p", "Top P", "Limits choices to the likeliest words.", { min: 0.05, max: 1, step: 0.05 });
    const [maxTokens, maxField] = number("max_tokens", "Longest answer", "In tokens, including the reasoning.", { min: 1, max: 131072, step: 1 });
    const thinking = h("input", { type: "checkbox", id: "o-thinking" });
    thinking.checked = options.thinking ?? defaults.thinking ?? true;

    openDialog("Chat settings", (close) => h("form", {
      class: "dialog-body",
      async onsubmit(e) {
        e.preventDefault();
        const value = (field) => (field.value === "" ? undefined : Number(field.value));
        localStorage.setItem(OPTIONS, JSON.stringify({
          temperature: value(temperature), top_p: value(topP), max_tokens: value(maxTokens),
          thinking: thinking.checked === (defaults.thinking ?? true) ? undefined : thinking.checked,
        }));
        const system_prompt = system.value.trim();
        await attempt(async () => {
          if (target.id) await api(`/api/conversations/${target.id}`, { method: "PATCH", body: { system_prompt } });
          target.system_prompt = system_prompt;
          close();
        });
      },
    },
      h("div", { class: "field" }, h("label", { for: "o-system" }, "Instructions for this chat"), system,
        h("small", {}, "DeepSeek advises putting instructions in your message instead, as R1 models follow them better there.")),
      h("label", { class: "check" }, thinking, "Think before answering (slower, usually better)"),
      h("div", { class: "field-row" }, temperatureField, topPField, maxField),
      h("p", { class: "muted small-print" }, "Empty fields use the server's defaults. These numbers apply to all chats in this browser."),
      h("div", { class: "actions" }, h("button", { class: "button primary" }, "Save"))));
  }

  // --- start ----------------------------------------------------------------------------------------

  health.addEventListener("change", refreshStatus, { signal });
  attach();
  renderThread();
  attempt(loadList);
  refreshStatus();
  open(running?.conv.id ?? sessionStorage.getItem(LAST));

  return () => { life.abort(); drawer(false); };
}
