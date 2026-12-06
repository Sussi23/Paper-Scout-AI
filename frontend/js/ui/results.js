// "Kết quả" workspace: tab bar, panel switching, mobile overlay and floating button.
import { t } from "../i18n.js";
import { on, state } from "../state.js";
import { renderActivity } from "./activity.js";
import { clear, h, icon } from "./dom.js";
import { renderGaps } from "./gaps.js";
import { renderPapers } from "./papers.js";
import { renderSummaries } from "./summaries.js";

const TABS = ["papers", "summaries", "gaps", "activity"];
const RESULT_STAGES = { venues: "papers", fulltext: "summaries", cards: "summaries", gaps: "gaps" };

function enabled(tab) {
  if (tab === "activity") return Boolean(state.job || state.run);
  return Boolean(state.run);
}

function stageNotes(tab) {
  const notes = [];
  for (const s of state.run?.stages || []) {
    if (RESULT_STAGES[s.name] !== tab || (s.status !== "degraded" && s.status !== "error")) continue;
    notes.push(h("div", { class: "note note-amber", role: "note" }, icon("warn"),
      h("span", null, t(s.status === "error" ? "results.stageError" : "results.stageDegraded", { stage: t(`stage.${s.name}`) }))));
  }
  return notes;
}

export function mountResults(root, fab) {
  const heading = h("h2", { id: "results-heading" });
  const hint = h("span", { class: "hint" });
  const closeBtn = h("button", { type: "button", class: "btn btn-icon results-close", onclick: () => document.body.classList.remove("results-open") }, icon("close"));
  const tabs = h("div", { class: "tabs", role: "tablist" });
  const panel = h("div", { class: "tab-panel", role: "tabpanel", id: "results-panel", tabindex: "-1" });
  root.append(h("div", { class: "results-head" }, heading, hint, closeBtn), tabs, panel);

  function selectTab(tab) {
    if (!enabled(tab)) return;
    state.activeTab = tab;
    renderAll();
  }

  function renderTabs() {
    clear(tabs);
    tabs.setAttribute("aria-label", t("results.tabs"));
    for (const tab of TABS) {
      const isOn = state.activeTab === tab;
      let count = null;
      if (tab === "papers" && state.run) count = (state.run.selected || []).length;
      if (tab === "gaps" && state.run) count = (state.run.gaps || []).length;
      tabs.append(h("button", {
        type: "button", class: "tab", role: "tab", id: `tab-${tab}`, "aria-selected": String(isOn), "aria-controls": "results-panel",
        tabindex: isOn ? "0" : "-1", disabled: !enabled(tab),
        onclick: () => selectTab(tab),
        onkeydown: (e) => {
          if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
          const avail = TABS.filter(enabled);
          const next = avail[(avail.indexOf(tab) + (e.key === "ArrowRight" ? 1 : avail.length - 1)) % avail.length];
          selectTab(next);
          document.getElementById(`tab-${next}`)?.focus();
        },
      }, t(`tab.${tab}`), count !== null ? h("span", { class: "count" }, String(count)) : null));
    }
  }

  function renderPanel() {
    const keepTop = panel.scrollTop;
    const nearBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80;
    clear(panel);
    panel.setAttribute("aria-labelledby", `tab-${state.activeTab}`);
    if (!enabled(state.activeTab)) {
      panel.append(h("div", { class: "empty" }, icon("results", 40), h("p", null, t("results.empty"))));
      return;
    }
    const tab = state.activeTab;
    panel.append(...stageNotes(tab));
    if (tab === "activity") panel.append(renderActivity());
    if (tab === "papers") panel.append(renderPapers());
    if (tab === "summaries") panel.append(renderSummaries());
    if (tab === "gaps") panel.append(renderGaps());
    const live = tab === "activity" && state.job && state.job.status !== "done";
    panel.scrollTop = live && nearBottom ? panel.scrollHeight : keepTop;
  }

  function renderHead() {
    heading.textContent = t("results.title");
    hint.textContent = state.run ? "" : t("results.hint");
    closeBtn.setAttribute("aria-label", t("common.close"));
    fab.hidden = !(state.job || state.run);
    clear(fab).append(icon("results"), h("span", null, t("results.open")), state.run ? h("span", { class: "badge", "aria-hidden": "true" }) : null);
  }

  let lastTab = null;
  function renderAll() {
    if (!enabled(state.activeTab)) state.activeTab = state.run ? "papers" : "activity";
    const tabChanged = lastTab !== state.activeTab;
    lastTab = state.activeTab;
    renderHead();
    renderTabs();
    if (tabChanged) panel.scrollTop = 0;
    renderPanel();
  }

  fab.addEventListener("click", () => {
    document.body.classList.add("results-open");
    document.getElementById(`tab-${state.activeTab}`)?.focus();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && document.body.classList.contains("results-open") && !document.querySelector(".drawer")) {
      document.body.classList.remove("results-open");
      fab.focus();
    }
  });

  on("tabs", renderAll);
  on("run", renderAll);
  on("lang", renderAll);
  on("job", () => {
    renderHead();
    if (state.activeTab === "activity") renderPanel();
    else renderTabs();
  });
  renderAll();
}
