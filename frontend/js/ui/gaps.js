// "Khoảng trống nghiên cứu" tab: disclaimer, gaps, supporting papers, verification with a compact job view.
import { highlightPaper, maxGapVerifications, verifyGap } from "../actions.js";
import { t, tEnum } from "../i18n.js";
import { runPapers, state } from "../state.js";
import { h, icon } from "./dom.js";
import { toast } from "./toast.js";

const VERDICT_CLASS = { likely_already_studied: "tag-green", partially_studied: "tag-amber", not_found_in_openalex: "tag-grey" };

function copy(text) {
  const done = () => toast(t("common.copied"));
  if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(done, () => {});
}

function verifyingView(model) {
  const calls = Object.values(model.llmByRole || {}).reduce((a, b) => a + b, 0);
  return h("div", { class: "note note-blue", role: "status" },
    h("span", { class: "pulse", "aria-hidden": "true", style: "margin-top: 6px" }),
    h("span", null, h("strong", null, t("gaps.verifying")),
      calls ? ` · ${t("activity.llmCalls").toLowerCase()}: ${calls}` : ""));
}

function verificationView(v) {
  const counts = v.counts || {};
  return h("div", { class: "verify-box" },
    h("div", { class: "gap-row" },
      h("span", { class: `tag verdict ${VERDICT_CLASS[v.verdict] || "tag-grey"}` }, tEnum("gaps.verdict", v.verdict)),
      typeof v.checked === "number" ? h("span", { class: "muted", style: "font-size: 14px" },
        [t("gaps.checked", { n: v.checked }), t("gaps.counts", { yes: counts.yes ?? 0, partly: counts.partly ?? 0, no: counts.no ?? 0 })].join(" · ")) : null),
    v.verdict === "not_found_in_openalex" ? h("div", { class: "note note-grey" }, icon("info"), h("span", null, t("gaps.notFoundNote"))) : null,
    v.queries?.length ? h("div", { class: "gap-row" }, h("span", { class: "kicker" }, t("gaps.searchedWith")),
      v.queries.map((q) => h("span", { class: "chip", style: "font-size: 13px" }, q))) : null,
    v.evidence?.length ? h("div", { class: "panel-section", style: "gap: 8px" },
      h("p", { class: "kicker", style: "margin: 0" }, t("gaps.evidence")),
      v.evidence.map((e) => h("div", { class: "evidence-item" },
        h("div", { class: "gap-row" },
          e.source_url ? h("a", { href: e.source_url, target: "_blank", rel: "noopener noreferrer", style: "font-weight: 600" }, e.title || e.paper_id)
            : h("strong", null, e.title || e.paper_id),
          e.year ? h("span", { class: "muted" }, String(e.year)) : null,
          e.judgement ? h("span", { class: `tag ${e.judgement === "yes" ? "tag-green" : "tag-amber"}` }, tEnum("gaps.judgement", e.judgement)) : null),
        e.reason ? h("blockquote", { class: "evidence", style: "margin: 0" }, e.reason) : null))) : null);
}

export function renderGaps() {
  const run = state.run;
  const gaps = run.gaps || [];
  const papers = runPapers();
  const max = maxGapVerifications();
  const used = run.gap_verifications_used || 0;
  const left = Math.max(0, max - used);
  const box = h("div", { class: "panel-section" });
  if (run.gaps_disclaimer) {
    box.append(h("div", { class: "note note-amber", role: "note" }, icon("warn"), h("span", null, run.gaps_disclaimer)));
  }
  if (!gaps.length) {
    box.append(h("div", { class: "empty" }, h("p", null, t("gaps.empty"))));
    return box;
  }
  box.append(h("div", { class: "muted", style: "font-size: 14px" }, left > 0 ? t("gaps.remaining", { n: left, max }) : t("gaps.limitReached")));
  for (const gap of gaps) {
    const job = state.gapJobs[gap.gap_id];
    const v = gap.verification;
    box.append(h("article", { class: "card gap-card", id: `gap-${gap.gap_id}` },
      h("div", { class: "gap-head" }, h("span", { class: "tag tag-accent" }, gap.gap_id), h("h3", null, gap.title)),
      gap.description ? h("p", { class: "gap-desc" }, gap.description) : null,
      gap.based_on?.length ? h("div", { class: "gap-row" }, h("span", { class: "kicker" }, t("gaps.basedOn")),
        gap.based_on.map((id) => {
          const title = papers.get(id)?.metadata?.title;
          return h("button", { type: "button", class: "chip", title: title || id, onclick: () => highlightPaper(id) },
            icon("link", 14), title ? (title.length > 70 ? `${title.slice(0, 68)}…` : title) : id);
        })) : null,
      gap.search_queries?.length ? h("div", { class: "gap-row" }, h("span", { class: "kicker" }, t("gaps.queries")),
        gap.search_queries.map((q) => h("button", { type: "button", class: "chip", title: t("gaps.copyQuery"), onclick: () => copy(q) }, icon("search", 14), q))) : null,
      v ? verificationView(v)
        : job ? verifyingView(job)
          : h("div", null, h("button", {
            type: "button", class: "btn btn-primary", disabled: left <= 0, "aria-disabled": left <= 0 ? "true" : null,
            title: left <= 0 ? t("gaps.limitReached") : null, onclick: () => verifyGap(gap.gap_id),
          }, icon("search", 16), t("gaps.verify")))));
  }
  return box;
}
