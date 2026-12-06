// Paper chat drawer: ask questions about one paper (POST /api/runs/{run_id}/papers/{paper_id}/chat).
// Esc closes, focus is trapped inside and returned to the opener.
import { askPaper, highlightPaper, paperChat } from "../actions.js";
import { t, tEnum } from "../i18n.js";
import { on, runPapers, state } from "../state.js";
import { clear, h, icon, markdown } from "./dom.js";
import { labelBadge } from "./format.js";

let current = null; // { paperId, opener, root, body, input, sendBtn, leftEl }

function sourceChips(msg, paperId) {
  const card = (state.run?.cards || []).find((c) => c.paper_id === paperId);
  const tools = msg.tools || [];
  const outside = tools.includes("get_references") && !tools.includes("get_citing_papers") ? "chatp.src.reference"
    : tools.includes("get_citing_papers") && !tools.includes("get_references") ? "chatp.src.citing" : "chatp.src.openalex";
  return (msg.refs || []).map((ref) => {
    const label = ref.title || ref.paper_id;
    if (ref.in_run && ref.paper_id === paperId) {
      const kind = card?.source === "fulltext" && tools.includes("get_paper_text") ? "chatp.src.fulltext_section" : "chatp.src.abstract";
      return h("span", { class: "chip", title: label }, icon("info", 12), t(kind));
    }
    if (ref.in_run) {
      return h("button", { type: "button", class: "chip", title: label, onclick: () => { close(); highlightPaper(ref.paper_id); } },
        icon("link", 12), `${t("chatp.src.run_paper")}: ${label.length > 48 ? `${label.slice(0, 46)}…` : label}`);
    }
    const text = `${t(outside)}: ${label.length > 48 ? `${label.slice(0, 46)}…` : label}${ref.year ? ` (${ref.year})` : ""}`;
    return ref.source_url
      ? h("a", { class: "chip", href: ref.source_url, target: "_blank", rel: "noopener noreferrer", title: label }, icon("link", 12), text)
      : h("span", { class: "chip", title: label }, text);
  });
}

function renderBody() {
  if (!current) return;
  const { paperId, body, input, sendBtn, leftEl, quick } = current;
  const chat = paperChat(paperId);
  const runOut = state.runQuestionsLeft === 0;
  const out = chat.left === 0 || runOut;
  clear(body);
  body.append(h("p", { class: "muted", style: "margin: 0; font-size: 14px" }, t("chatp.intro")));
  for (const m of chat.messages) {
    if (m.role === "user") {
      body.append(h("div", { class: "msg msg-user" }, h("div", { class: "bubble bubble-user", style: "font-size: 15px" }, m.text)));
    } else if (m.role === "assistant") {
      const chips = sourceChips(m, paperId);
      body.append(h("div", { class: "msg" }, h("div", { class: "bubble bubble-assistant", style: "font-size: 15px; display: flex; flex-direction: column; gap: 10px" },
        markdown(m.answer), chips.length ? h("div", { class: "src-chips" }, chips) : null)));
    } else {
      body.append(h("div", { class: "msg", role: "alert" }, h("div", { class: "bubble bubble-error" }, h("span", null, m.text),
        m.retry ? h("button", { type: "button", class: "btn btn-sm", onclick: m.retry }, icon("refresh", 16), t("common.retry")) : null)));
    }
  }
  if (chat.busy) {
    body.append(h("div", { class: "msg" }, h("div", { class: "typing", "aria-hidden": "true" }, h("span"), h("span"), h("span")),
      h("span", { class: "muted", role: "status", style: "font-size: 13px" }, t("chatp.thinking"))));
  }
  body.scrollTop = body.scrollHeight;
  const locked = chat.busy || out;
  input.disabled = locked;
  sendBtn.disabled = locked;
  quick.querySelectorAll("button").forEach((b) => { b.disabled = locked; });
  leftEl.className = `left-count${out ? " is-zero" : ""}`;
  leftEl.textContent = runOut ? t("chatp.runNone") : chat.left === 0 ? t("chatp.none") : typeof chat.left === "number" ? t("chatp.left", { n: chat.left }) : "";
}

function trapFocus(e) {
  if (!current) return;
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation(); // don't also close the mobile results overlay
    close();
    return;
  }
  if (e.key !== "Tab") return;
  const items = [...current.root.querySelectorAll("button, a[href], textarea, input, select, [tabindex]:not([tabindex='-1'])")]
    .filter((el) => !el.disabled && el.offsetParent !== null);
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}

export function close() {
  if (!current) return;
  const { opener } = current;
  clear(document.getElementById("drawer-root"));
  document.removeEventListener("keydown", trapFocus, true);
  current = null;
  if (opener && document.contains(opener)) opener.focus();
}

export function openPaperChat(paperId, opener) {
  close();
  const p = runPapers().get(paperId);
  if (!p) return;
  const m = p.metadata || {};
  const titleId = "drawer-title";
  const input = h("textarea", { id: "paper-q", rows: "1", maxlength: "1000", placeholder: t("chatp.placeholder") });
  const sendBtn = h("button", { type: "submit", class: "btn btn-primary" }, t("chatp.ask"));
  const leftEl = h("span", { class: "left-count", "aria-live": "polite" });
  const body = h("div", { class: "drawer-body", "aria-live": "polite" });
  const ask = (q) => {
    askPaper(paperId, q);
    input.value = "";
  };
  const quick = h("div", { class: "chips" },
    ["chatp.q1", "chatp.q2", "chatp.q3", "chatp.q4"].map((k) => h("button", { type: "button", class: "chip", onclick: () => ask(t(k)) }, t(k))));
  const form = h("form", { class: "drawer-foot", onsubmit: (e) => { e.preventDefault(); ask(input.value); } },
    quick,
    h("label", { for: "paper-q", class: "sr-only" }, t("chatp.placeholder")),
    h("div", { class: "row" }, input, sendBtn),
    leftEl);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
  });
  const sub = [m.venue_name, m.year].filter(Boolean).join(" · ");
  const drawer = h("aside", { class: "drawer", role: "dialog", "aria-modal": "true", "aria-labelledby": titleId },
    h("div", { class: "drawer-head" },
      h("div", { class: "titles" },
        h("span", { class: "kicker", style: "margin: 0" }, t("chatp.title")),
        h("h2", { class: "drawer-title", id: titleId }, m.title || paperId),
        h("div", { class: "drawer-sub" }, sub ? h("span", null, sub) : null, labelBadge(p.label), p.paper_type ? h("span", { class: "tag" }, tEnum("ptype", p.paper_type)) : null)),
      h("button", { type: "button", class: "btn btn-icon", "aria-label": t("common.close"), onclick: close }, icon("close"))),
    body, form);
  const root = document.getElementById("drawer-root");
  root.append(h("div", { class: "drawer-backdrop", onclick: close }), drawer);
  current = { paperId, opener, root: drawer, body, input, sendBtn, leftEl, quick };
  document.addEventListener("keydown", trapFocus, true);
  renderBody();
  input.focus();
}

on("paperchat", renderBody);
on("paperchat-close", close);
on("lang", () => {
  if (current) openPaperChat(current.paperId, current.opener);
});
