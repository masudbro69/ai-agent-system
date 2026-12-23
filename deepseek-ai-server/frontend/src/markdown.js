import { marked } from "/public/vendor/marked.js";
import DOMPurify from "/public/vendor/purify.js";
import hljs from "/public/vendor/highlight.js";
import { copyButton, h } from "./dom.js";

marked.use({ gfm: true, breaks: true });

DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A") {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer nofollow");
  }
});

/** Model output is untrusted: everything passes through DOMPurify, and remote images are dropped. */
export function renderMarkdown(target, source) {
  const clean = DOMPurify.sanitize(marked.parse(source), {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["style", "form", "button", "textarea", "select", "img", "video", "audio", "iframe"],
    FORBID_ATTR: ["style", "class", "id", "name"],
    ADD_ATTR: ["target"],
    RETURN_DOM_FRAGMENT: true,
  });
  // DOMPurify drops the class that names the language, so read it from the parsed source instead.
  const languages = [];
  marked.walkTokens(marked.lexer(source), (t) => { if (t.type === "code") languages.push(t.lang?.split(/\s/)[0]); });

  clean.querySelectorAll("pre > code").forEach((code, i) => {
    const text = code.textContent;
    const language = languages[i] && hljs.getLanguage(languages[i]) ? languages[i] : null;
    if (language) code.innerHTML = hljs.highlight(text, { language }).value; // hljs escapes its input
    const block = h("div", { class: "code" });
    code.parentElement.replaceWith(block);
    block.append(
      h("div", { class: "code-bar" }, h("span", {}, languages[i] || "text"),
        copyButton(() => text.replace(/\n$/, ""), "Copy code")),
      h("pre", { tabindex: "0" }, code));
  });
  clean.querySelectorAll("table").forEach((table) => {
    const wrap = h("div", { class: "table-wrap", tabindex: "0" });
    table.replaceWith(wrap);
    wrap.append(table);
  });
  target.replaceChildren(clean);
}
