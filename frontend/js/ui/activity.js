// "Hoạt động agent" tab: stage stepper, search budget, queries, LLM calls by role, timeline with guard notes.
import { formatClock, formatLatency, t, tEnum } from "../i18n.js";
import { state } from "../state.js";
import { h, icon } from "./dom.js";
import { searchesText, stepper } from "./progress.js";

const TOOL_ICON = { search_papers: "search", find_related_papers: "link", record_screening: "filter", finish_research: "flag" };

function stepItem(item) {
  const failed = item.status === "error" || item.status === "rejected";
  const time = [item.latencyMs !== null && item.latencyMs !== undefined ? formatLatency(item.latencyMs) : null, item.ts ? formatClock(item.ts) : null]
    .filter(Boolean).join(" · ");
  return h("li", { class: `card step-card${failed ? " is-error" : ""}` },
    h("div", { class: "step-head" },
      h("span", { class: "step-icon" }, icon(TOOL_ICON[item.tool] || "spark", 16)),
      h("strong", null, `${t("activity.step", { n: item.step ?? "?" })} · ${tEnum("tool", item.tool)}`),
      failed ? h("span", { class: "tag tag-red" }, t(item.status === "rejected" ? "activity.toolRejected" : "activity.toolError", { code: item.errorCode || item.status })) : null,
      h("span", { class: "step-time" }, item.done ? time : t("activity.running"))),
    item.rationale ? h("blockquote", { class: "rationale" }, item.rationale) : null,
    item.summary ? h("div", { class: "step-summary" }, item.summary) : null);
}

function noteItem(item) {
  if (item.kind === "guard") {
    const known = ["ABSTRACT_REQUIRED", "YEAR_IGNORED", "PREMATURE_FINISH_CONFIRM", "CLARIFY_FIRST"].includes(item.code);
    return h("li", { class: "note note-amber" }, icon("warn"),
      h("span", null, h("strong", null, known ? t(`guard.${item.code}`) : item.code),
        item.step !== null && item.step !== undefined ? ` · ${t("activity.step", { n: item.step }).toLowerCase()}` : ""));
  }
  if (item.kind === "fallback") {
    return h("li", { class: "note note-amber" }, icon("refresh"), h("span", null, t("activity.fallback", { model: item.model ? `: ${item.model}` : "" })));
  }
  if (item.kind === "cache") return h("li", { class: "note note-blue" }, icon("info"), h("span", null, t("activity.cacheHit")));
  if (item.kind === "pipeline") return h("li", { class: "note note-amber" }, icon("warn"), h("span", null, t("activity.pipelineError")));
  return null;
}

export function renderActivity() {
  const model = state.job;
  if (!model) {
    return h("div", { class: "empty" }, icon("spark", 36), h("p", null, t("activity.empty")));
  }
  const budgetPct = model.maxSearches ? Math.min(100, Math.round((model.searchesUsed / model.maxSearches) * 100)) : null;
  const roles = Object.entries(model.llmByRole);
  return h("div", { class: "panel-section" },
    model.fromHistory ? h("div", { class: "note note-grey" }, icon("info"), h("span", null, t("activity.fromHistory"))) : null,
    h("div", { class: "card" }, stepper(model)),
    h("div", { class: "activity-grid" },
      h("div", { class: "card mini-card" },
        h("div", { class: "mini-card-head" }, h("strong", null, t("activity.budget")), h("span", { class: "muted" }, searchesText(model))),
        budgetPct !== null ? h("div", { class: "bar", role: "progressbar", "aria-label": t("activity.budget"),
          "aria-valuemin": "0", "aria-valuemax": String(model.maxSearches), "aria-valuenow": String(model.searchesUsed) },
        h("span", { style: `width: ${budgetPct}%` })) : null,
        h("p", { class: "kicker", style: "margin: 4px 0 0" }, t("activity.queries")),
        model.queries.length ? h("div", { class: "chips" }, model.queries.map((q) => h("span", { class: "chip", style: "font-size: 13px" }, q)))
          : h("span", { class: "muted", style: "font-size: 14px" }, t("activity.noQueries"))),
      h("div", { class: "card mini-card" },
        h("div", { class: "mini-card-head" }, h("strong", null, t("activity.llmCalls"))),
        roles.length ? h("div", { class: "chips" }, roles.map(([role, n]) => h("span", { class: "chip", style: "font-size: 13px" },
          tEnum("role", role), " ", h("strong", null, String(n)))))
          : h("span", { class: "muted", style: "font-size: 14px" }, t("activity.noLlmCalls")))),
    h("h3", { class: "group-title" }, t("activity.timeline")),
    model.timeline.length
      ? h("ol", { class: "timeline", "aria-label": t("activity.timeline") }, model.timeline.map((it) => (it.type === "step" ? stepItem(it) : noteItem(it))))
      : h("p", { class: "muted" }, model.status === "queued" ? t("progress.queued") : t("activity.running")));
}
