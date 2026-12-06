// The research-plan card in the chat: read-only view, inline edit form, confirm.
import { confirmPlan } from "../actions.js";
import { getLang, t, tEnum } from "../i18n.js";
import { emit, state } from "../state.js";
import { h, icon } from "./dom.js";

const PURPOSES = ["find_methods", "find_datasets", "overview", "compare_approaches", "other"];
const LIST_FIELDS = ["core_concepts", "search_angles", "inclusion_criteria", "exclusion_criteria"];

function list(items, asChips) {
  const values = Array.isArray(items) ? items.filter(Boolean) : [];
  if (!values.length) return h("div", { class: "muted" }, t("plan.none"));
  if (asChips) return h("div", { class: "chips" }, values.map((v) => h("span", { class: "chip" }, v)));
  return h("ul", null, values.map((v) => h("li", null, v)));
}

function years(plan) {
  const from = plan.year_from ?? null;
  const to = plan.year_to ?? null;
  if (from === null && to === null) return t("plan.anyYear");
  return `${from ?? "…"}–${to ?? "…"}`;
}

function viewBody(plan) {
  return h("div", { class: "plan-body" },
    h("div", { class: "full" }, h("p", { class: "kicker" }, t("plan.problem")), h("div", { class: "plan-problem" }, plan.research_problem || "")),
    h("div", null, h("p", { class: "kicker" }, t("plan.purpose")), h("span", { class: "chip chip-accent" }, tEnum("purpose", plan.purpose || "other"))),
    h("div", null, h("p", { class: "kicker" }, `${t("plan.years")} · ${t("plan.numPapers")}`),
      h("div", null, `${years(plan)} · ${t("plan.papersN", { n: plan.num_papers ?? "?" })}`)),
    h("div", { class: "full" }, h("p", { class: "kicker" }, t("plan.concepts")), list(plan.core_concepts, true)),
    h("div", { class: "full" }, h("p", { class: "kicker" }, t("plan.angles")), list(plan.search_angles, true)),
    h("div", null, h("p", { class: "kicker" }, t("plan.inclusion")), list(plan.inclusion_criteria)),
    h("div", null, h("p", { class: "kicker" }, t("plan.exclusion")), list(plan.exclusion_criteria)));
}

function draftFrom(plan) {
  return {
    research_problem: plan.research_problem || "",
    purpose: PURPOSES.includes(plan.purpose) ? plan.purpose : "other",
    core_concepts: (plan.core_concepts || []).join("\n"),
    search_angles: (plan.search_angles || []).join("\n"),
    inclusion_criteria: (plan.inclusion_criteria || []).join("\n"),
    exclusion_criteria: (plan.exclusion_criteria || []).join("\n"),
    year_from: plan.year_from ?? "",
    year_to: plan.year_to ?? "",
    num_papers: plan.num_papers ?? 10,
  };
}

const lines = (text) => String(text).split("\n").map((s) => s.trim()).filter(Boolean);

/** Validates the draft; returns { plan, errors, bad } where bad lists invalid field names. */
function validate(draft) {
  const errors = [];
  const bad = new Set();
  const plan = { research_problem: draft.research_problem.trim().replace(/\s+/g, " "), purpose: draft.purpose };
  for (const f of LIST_FIELDS) plan[f] = lines(draft[f]);
  if (plan.research_problem.length < 3 || plan.research_problem.length > 300) { errors.push(t("plan.err.problem")); bad.add("research_problem"); }
  if (plan.core_concepts.length < 2 || plan.core_concepts.length > 6) { errors.push(t("plan.err.concepts")); bad.add("core_concepts"); }
  if (plan.search_angles.length < 1 || plan.search_angles.length > 4) { errors.push(t("plan.err.angles")); bad.add("search_angles"); }
  for (const f of ["inclusion_criteria", "exclusion_criteria"]) {
    if (plan[f].length > 10) { errors.push(t("plan.err.criteria")); bad.add(f); }
  }
  const num = Number(draft.num_papers);
  if (!Number.isInteger(num) || num < 1 || num > 30) { errors.push(t("plan.err.num")); bad.add("num_papers"); }
  plan.num_papers = num;
  for (const f of ["year_from", "year_to"]) {
    const raw = String(draft[f]).trim();
    if (raw === "") plan[f] = null;
    else if (/^\d{1,4}$/.test(raw)) plan[f] = Number(raw);
    else { errors.push(t("plan.err.yearFormat")); bad.add(f); plan[f] = null; }
  }
  if (plan.year_from !== null && plan.year_to !== null && plan.year_from > plan.year_to) {
    errors.push(t("plan.err.years")); bad.add("year_from"); bad.add("year_to");
  }
  return { plan, errors: [...new Set(errors)], bad };
}

/** Fields that differ from the proposed plan, plus `language` when the UI language differs. */
function overridesFor(edited, original) {
  const out = {};
  for (const [key, value] of Object.entries(edited || {})) {
    if (JSON.stringify(value) !== JSON.stringify(original[key] ?? (Array.isArray(value) ? [] : null))) out[key] = value;
  }
  const lang = getLang();
  if (original.language && original.language !== lang) out.language = lang;
  return out;
}

function field(id, label, input, hint) {
  return h("div", { class: "form-field" }, h("label", { for: id }, label), input, hint ? h("span", { class: "hint" }, hint) : null);
}

function editBody(plan) {
  if (!state.planDraft) state.planDraft = draftFrom(plan);
  const draft = state.planDraft;
  const bad = state.planBadFields || new Set();
  const bind = (name) => ({
    id: `plan-${name}`,
    class: bad.has(name) ? "field-invalid" : null,
    "aria-invalid": bad.has(name) ? "true" : null,
    oninput: (e) => { draft[name] = e.target.value; },
    onchange: (e) => { draft[name] = e.target.value; },
  });
  const textarea = (name, rows) => h("textarea", { ...bind(name), rows: String(rows) }, draft[name]);
  return h("div", { class: "plan-body" },
    state.planErrors.length ? h("ul", { class: "form-errors", role: "alert" }, state.planErrors.map((e) => h("li", null, e))) : null,
    h("div", { class: "full" }, field("plan-research_problem", t("plan.problem"), textarea("research_problem", 2))),
    field("plan-purpose", t("plan.purpose"), h("select", bind("purpose"),
      PURPOSES.map((p) => h("option", { value: p, selected: draft.purpose === p }, tEnum("purpose", p))))),
    field("plan-num_papers", t("plan.numPapers"), h("input", { ...bind("num_papers"), type: "number", min: "1", max: "30", step: "1", value: String(draft.num_papers), inputmode: "numeric" }), "1–30"),
    field("plan-year_from", t("plan.fromYear"), h("input", { ...bind("year_from"), type: "number", min: "1900", max: "2100", value: String(draft.year_from), placeholder: t("plan.anyYear"), inputmode: "numeric" })),
    field("plan-year_to", t("plan.toYear"), h("input", { ...bind("year_to"), type: "number", min: "1900", max: "2100", value: String(draft.year_to), placeholder: t("plan.anyYear"), inputmode: "numeric" })),
    h("div", { class: "full" }, field("plan-core_concepts", t("plan.concepts"), textarea("core_concepts", 3), `${t("plan.onePerLine")} (2–6)`)),
    h("div", { class: "full" }, field("plan-search_angles", t("plan.angles"), textarea("search_angles", 3), `${t("plan.onePerLine")} (1–4)`)),
    field("plan-inclusion_criteria", t("plan.inclusion"), textarea("inclusion_criteria", 3), t("plan.onePerLine")),
    field("plan-exclusion_criteria", t("plan.exclusion"), textarea("exclusion_criteria", 3), t("plan.onePerLine")));
}

function startEdit() {
  state.planEditing = true;
  state.planDraft = null;
  state.planErrors = [];
  state.planBadFields = new Set();
  emit("chat");
  requestAnimationFrame(() => document.getElementById("plan-research_problem")?.focus());
}

function cancelEdit() {
  state.planEditing = false;
  state.planDraft = null;
  state.planErrors = [];
  state.planBadFields = new Set();
  emit("chat");
}

function submit(plan) {
  if (state.planEditing && state.planDraft) {
    const { plan: edited, errors, bad } = validate(state.planDraft);
    state.planBadFields = bad;
    if (errors.length) {
      state.planErrors = errors;
      emit("chat");
      return;
    }
    confirmPlan(overridesFor(edited, plan));
  } else {
    confirmPlan(overridesFor(null, plan));
  }
}

/**
 * kind: "active" (latest, waiting for confirmation), "confirmed" (latest, research started) or "old".
 */
export function planCard(plan, kind) {
  const p = kind === "confirmed" && state.pendingPlan ? state.pendingPlan : plan || {};
  const head = h("div", { class: "plan-head" },
    icon("plan", 20),
    h("h3", null, t("plan.title")),
    kind === "confirmed" ? h("span", { class: "tag tag-green" }, t("plan.confirmed")) : null,
    kind === "old" ? h("span", { class: "tag tag-grey" }, t("plan.superseded")) : null,
    kind !== "old" && state.planVersion ? h("span", { class: "tag tag-accent" }, t("plan.version", { v: state.planVersion })) : null);
  if (kind === "old") return h("article", { class: "card plan-card is-old", "aria-label": t("plan.title") }, head);

  const editing = kind === "active" && state.planEditing;
  const busy = state.busy;
  return h("article", { class: "card plan-card", "aria-label": t("plan.title") },
    head,
    editing ? editBody(p) : viewBody(p),
    kind === "active" ? h("div", { class: "plan-actions" },
      h("button", { type: "button", class: "btn btn-primary", disabled: busy, onclick: () => submit(plan) }, icon("search", 16), t("plan.confirm")),
      editing
        ? h("button", { type: "button", class: "btn", disabled: busy, onclick: cancelEdit }, t("common.cancel"))
        : h("button", { type: "button", class: "btn btn-secondary", disabled: busy, onclick: startEdit }, icon("edit", 16), t("plan.edit"))) : null);
}
