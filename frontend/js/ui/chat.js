// Chat pane: welcome, messages by `kind`, plan card, live progress card, result summary, composer.
import { newSession, openTab, sendMessage, skipClarify } from "../actions.js";
import { t, tEnum } from "../i18n.js";
import { on, state } from "../state.js";
import { planCard } from "./plan.js";
import { progressCard } from "./progress.js";
import { clear, h, icon, markdown } from "./dom.js";
import { LABEL_CLASS, LABELS } from "./format.js";

function welcome() {
  const examples = ["chat.example1", "chat.example2", "chat.example3"].map((key) => h("button", {
    type: "button", class: "chip",
    onclick: () => {
      const input = document.getElementById("chat-input");
      input.value = t(key);
      input.dispatchEvent(new Event("input"));
      input.focus();
    },
  }, t(key)));
  return h("div", { class: "msg" },
    h("div", { class: "bubble bubble-assistant" }, markdown(t("chat.welcome"))),
    h("div", { class: "welcome-examples" }, h("p", { class: "kicker" }, t("chat.examples")), ...examples));
}

function summaryCard(content) {
  const counts = content.label_counts || {};
  const status = content.status || "completed";
  const statusClass = status === "completed" ? "tag-green" : status === "partial" ? "tag-amber" : "tag-red";
  const rejected = state.run && state.run.run_id === content.run_id && state.run.terminated_by === "screening_rejected";
  const canOpen = Boolean(state.run && state.run.run_id === content.run_id);
  return h("article", { class: "card progress-card", "aria-label": t("summary.title") },
    h("div", { class: "progress-head" },
      h("span", { class: `tag ${statusClass}` }, tEnum("summary.status", status)),
      h("strong", null, t("summary.title"))),
    content.message ? h("p", { style: "margin: 0; font-size: 16px" }, content.message) : null,
    rejected ? h("div", { class: "note note-amber" }, icon("warn"), h("span", null, t("summary.screeningRejected"))) : null,
    typeof content.selected === "number" ? h("div", { class: "progress-meta" }, t("summary.selected", { n: content.selected })) : null,
    Object.keys(counts).length ? h("div", { class: "chips" },
      LABELS.filter((l) => l in counts).map((l) => h("span", { class: `chip tag ${LABEL_CLASS[l]}` }, tEnum("label", l), " ", h("strong", null, String(counts[l]))))) : null,
    canOpen ? h("div", { class: "chips" },
      h("button", { type: "button", class: "btn btn-primary", onclick: () => openTab("papers") }, t("summary.openPapers")),
      h("button", { type: "button", class: "btn btn-secondary", onclick: () => openTab("summaries") }, t("summary.openSummaries")),
      h("button", { type: "button", class: "btn btn-secondary", onclick: () => openTab("gaps") }, t("summary.openGaps"))) : null);
}

function statusLine(content) {
  if (content && typeof content === "object" && content.message === "research_started") {
    return h("div", { class: "status-line" }, icon("check"), t("chat.researchStarted"));
  }
  return h("div", { class: "status-line" }, icon("info"), typeof content === "string" ? content : "");
}

function renderMessage(m, ctx) {
  if (m.role === "user") {
    return h("div", { class: "msg msg-user" },
      h("span", { class: "sr-only" }, t("chat.you")),
      h("div", { class: "bubble bubble-user" }, String(m.content ?? "")));
  }
  switch (m.kind) {
    case "question":
      return h("div", { class: "msg" },
        h("span", { class: "tag tag-accent", style: "align-self: flex-start" }, t("chat.clarifyTag")),
        h("div", { class: "bubble bubble-assistant" }, markdown(m.content)),
        ctx.isLast && !state.busy && state.sessionState !== "running"
          ? h("button", { type: "button", class: "btn btn-sm btn-secondary", style: "align-self: flex-start", onclick: skipClarify }, t("chat.skipClarify"))
          : null);
    case "plan": {
      const kind = !ctx.isLatestPlan ? "old" : state.sessionState === "plan_proposed" ? "active" : "confirmed";
      return planCard(m.content, kind);
    }
    case "status":
      return statusLine(m.content);
    case "result_summary":
      return summaryCard(m.content || {});
    case "chat_reply":
      return h("div", { class: "msg" },
        h("span", { class: "tag", style: "align-self: flex-start" }, t("chat.modeChat")),
        h("div", { class: "bubble bubble-assistant" }, markdown(typeof m.content === "string" ? m.content : "")));
    case "error":
      return h("div", { class: "msg", role: "alert" },
        h("div", { class: "bubble bubble-error" },
          h("span", null, m.content.text),
          m.content.retry || m.content.newSession ? h("div", { class: "chips" },
            m.content.retry ? h("button", { type: "button", class: "btn btn-sm", onclick: m.content.retry }, icon("refresh", 16), t("common.retry")) : null,
            m.content.newSession ? h("button", { type: "button", class: "btn btn-sm btn-primary", onclick: newSession }, t("header.newSession")) : null) : null));
    case "text":
    default:
      return h("div", { class: "msg" }, h("div", { class: "bubble bubble-assistant" }, markdown(typeof m.content === "string" ? m.content : "")));
  }
}

export function mountChat(root) {
  const list = h("div", { class: "chat-scroll", id: "chat-log", role: "log", "aria-live": "polite", "aria-label": t("chat.region") });
  const input = h("textarea", { id: "chat-input", rows: "2", maxlength: "2000" });
  const sendBtn = h("button", { type: "submit", class: "btn btn-primary" });
  const meta = h("div", { class: "composer-meta", "aria-live": "polite" });
  const label = h("label", { for: "chat-input", class: "sr-only" });
  const heading = h("h2", { id: "chat-heading", class: "sr-only" });
  const modeLabel = h("label", { for: "chat-mode", class: "composer-mode-label" });
  const modeSelect = h("select", { id: "chat-mode", class: "composer-mode" });
  modeSelect.addEventListener("change", () => {
    state.chatMode = modeSelect.value === "chat" ? "chat" : "plan";
    renderComposer();
    input.focus();
  });
  const tools = h("div", { class: "composer-tools" }, h("div", { class: "composer-mode-wrap" }, modeLabel, modeSelect), meta);
  const form = h("form", { class: "composer" }, label, h("div", { class: "composer-row" }, input, sendBtn), tools);
  root.append(heading, list, form);

  const autosize = () => {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
    const n = input.value.length;
    meta.textContent = n > 1500 ? t("chat.charCount", { n }) : "";
  };
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      form.requestSubmit();
    }
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = input.value;
    if (!text.trim() || state.busy || (state.sessionState === "running" && state.chatMode !== "chat")) return;
    input.value = "";
    autosize();
    await sendMessage(text);
    if (!input.disabled) input.focus();
  });

  let lastCount = -1;
  let lastBusy = false;

  function renderComposer() {
    const chat = state.chatMode === "chat";
    const locked = state.busy || (state.sessionState === "running" && !chat); // chat stays open while research runs
    input.disabled = locked;
    sendBtn.disabled = locked;
    modeSelect.disabled = state.busy;
    input.placeholder = locked ? t("chat.placeholderBusy") : chat ? t("chat.placeholderChat") : t("chat.placeholder");
    modeLabel.textContent = t("chat.mode");
    clear(modeSelect).append(
      h("option", { value: "plan" }, t("chat.modePlan")),
      h("option", { value: "chat" }, t("chat.modeChat")));
    modeSelect.value = state.chatMode;
    label.textContent = t("chat.inputLabel");
    heading.textContent = t("chat.region");
    clear(sendBtn).append(icon("send", 16), h("span", null, t("chat.send")));
  }

  function renderMessages() {
    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 120;
    const prevTop = list.scrollTop;
    clear(list);
    list.append(welcome());
    const msgs = state.messages;
    let latestPlan = -1;
    let started = -1;
    msgs.forEach((m, i) => {
      if (m.kind === "plan") latestPlan = i;
      if (m.kind === "status" && m.content?.message === "research_started") started = i;
    });
    msgs.forEach((m, i) => {
      list.append(renderMessage(m, { isLast: i === msgs.length - 1, isLatestPlan: i === latestPlan }));
      if (i === started && state.job) list.append(progressCard(state.job));
    });
    if (state.job && started < 0) list.append(progressCard(state.job));
    if (state.busy) {
      list.append(h("div", { class: "typing", role: "status", "aria-label": t("chat.typing") }, h("span"), h("span"), h("span")));
    }
    const changed = msgs.length !== lastCount || state.busy !== lastBusy;
    lastCount = msgs.length;
    lastBusy = state.busy;
    if (changed || nearBottom) list.scrollTop = list.scrollHeight;
    else list.scrollTop = prevTop;
  }

  function updateProgress() {
    const old = document.getElementById("progress-card");
    if (old && state.job) old.replaceWith(progressCard(state.job));
    else if (!old && state.job) renderMessages();
  }

  on("chat", () => { renderMessages(); renderComposer(); });
  on("job", updateProgress);
  on("run", renderMessages);
  on("lang", () => { renderMessages(); renderComposer(); autosize(); });
  renderMessages();
  renderComposer();
}
