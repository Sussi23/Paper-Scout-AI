// Stage stepper and the compact live-progress card shown in the chat.
import { openTab } from "../actions.js";
import { t } from "../i18n.js";
import { currentStage, STEPS, stepsDone } from "../jobmodel.js";
import { h, icon } from "./dom.js";

const STATUS_CLASS = { done: "is-done", active: "is-active", degraded: "is-degraded", skipped: "is-skipped", error: "is-error" };

export function stepper(model, { compact = false } = {}) {
  return h("ol", { class: `stepper${compact ? " stepper-compact" : ""}`, "aria-label": t("progress.title") },
    STEPS.map((key) => {
      const status = model.stages[key] || "pending";
      const mark = status === "done" ? icon("check", compact ? 12 : 16)
        : status === "error" ? icon("close", compact ? 12 : 14)
          : status === "degraded" ? icon("warn", compact ? 12 : 14) : null;
      return h("li", { class: STATUS_CLASS[status] || "", title: `${t(`stage.${key}`)}: ${t(`stageStatus.${status}`)}` },
        h("span", { class: "dot" }, mark),
        h("span", { class: "lbl" }, t(`stage.${key}`)),
        h("span", { class: "sr-only" }, t(`stageStatus.${status}`)));
    }));
}

export function searchesText(model) {
  return model.maxSearches
    ? t("progress.searches", { used: model.searchesUsed, max: model.maxSearches })
    : t("progress.searchesNoMax", { used: model.searchesUsed });
}

export function progressCard(model) {
  const stage = currentStage(model);
  const title = model.status === "done" ? t("progress.done")
    : model.status === "error" ? t("progress.error")
      : model.status === "queued" ? t("progress.queued")
        : t("progress.running", { stage: stage ? t(`stage.${stage}`) : "…" });
  const steps = model.timeline.filter((x) => x.type === "step").length;
  const done = stepsDone(model);
  return h("article", { class: "card progress-card", id: "progress-card", "aria-label": t("progress.title") },
    h("div", { class: "progress-head" },
      h("span", { class: `pulse${model.status === "done" ? " is-done" : model.status === "error" ? " is-error" : ""}`, "aria-hidden": "true" }),
      h("strong", { role: "status", "aria-live": "polite" }, title),
      h("button", { type: "button", class: "link-btn", onclick: () => openTab("activity") }, t("progress.viewActivity"))),
    stepper(model, { compact: true }),
    h("div", { class: "bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(STEPS.length), "aria-valuenow": String(done), "aria-label": t("progress.title") },
      h("span", { style: `width: ${Math.round((done / STEPS.length) * 100)}%` })),
    h("div", { class: "progress-meta" }, [searchesText(model), t("progress.steps", { n: steps })].join(" · ")),
    model.transport === "polling" && model.status !== "done" ? h("div", { class: "progress-meta muted" }, t("progress.reconnecting")) : null);
}
