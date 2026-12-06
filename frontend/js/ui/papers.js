// "Bài báo" tab: grouping by `groups`, filters, sort, "show all screened", paper cards, CSV export.
import { api, MOCK } from "../api.js";
import { showSummary } from "../actions.js";
import { formatNumber, t, tEnum } from "../i18n.js";
import { emit, runPapers, state } from "../state.js";
import { clear, h, icon } from "./dom.js";
import { authorsText, LABELS, labelBadge } from "./format.js";
import { openPaperChat } from "./paperchat.js";

const TYPES = ["review", "method", "empirical", "dataset_benchmark", "other"];
const GROUP_KEYS = { type: "by_type", venue: "by_venue_type", quartile: "by_quartile" };

function groupName(mode, key) {
  if (mode === "type") return tEnum("ptype", key);
  if (mode === "venue") return tEnum("venue", key);
  if (mode === "quartile") return tEnum("quartile", key);
  return key;
}

function keyOf(mode, p) {
  if (mode === "type") return p.paper_type || "other";
  if (mode === "venue") return p.metadata?.venue_type || "unknown";
  return p.ranking?.sjr_quartile || "Unranked";
}

function quartileOrder(a, b) {
  const rank = (k) => (/^Q[1-4]$/.test(k) ? Number(k[1]) : k === "Unranked" ? 9 : 8);
  return rank(a) - rank(b) || a.localeCompare(b);
}

/** Ordered [key, papers[]] buckets. Uses the API's `groups` for selected papers; computes keys for "show all". */
function buildGroups(papers, mode) {
  if (mode === "none") return [["", papers]];
  const byId = new Map(papers.map((p) => [p.metadata.paper_id, p]));
  const buckets = new Map();
  const apiGroups = state.run?.groups?.[GROUP_KEYS[mode]];
  if (apiGroups && !state.papersView.showAll) {
    for (const [key, ids] of Object.entries(apiGroups)) {
      const items = (ids || []).map((id) => byId.get(id)).filter(Boolean);
      if (items.length) buckets.set(key, items);
      items.forEach((p) => byId.delete(p.metadata.paper_id));
    }
    // papers the API did not group (should not happen) keep their computed key
    for (const p of byId.values()) {
      const key = keyOf(mode, p);
      buckets.set(key, [...(buckets.get(key) || []), p]);
    }
  } else {
    for (const p of papers) {
      const key = keyOf(mode, p);
      buckets.set(key, [...(buckets.get(key) || []), p]);
    }
  }
  const entries = [...buckets.entries()];
  if (mode === "quartile") entries.sort((a, b) => quartileOrder(a[0], b[0]));
  if (mode === "venue") entries.sort((a, b) => (a[0] === "unknown") - (b[0] === "unknown"));
  return entries;
}

function basePapers() {
  const run = state.run;
  const all = runPapers();
  const order = [...(run.selected_ids || (run.selected || []).map((s) => s.metadata.paper_id))];
  if (state.papersView.showAll) {
    for (const s of run.screened || []) if (!order.includes(s.metadata.paper_id)) order.push(s.metadata.paper_id);
  }
  return order.map((id) => all.get(id)).filter(Boolean);
}

function applyFilters(papers) {
  const v = state.papersView;
  const yf = v.yearFrom === "" ? null : Number(v.yearFrom);
  const yt = v.yearTo === "" ? null : Number(v.yearTo);
  let out = papers.filter((p) => {
    if (v.label && p.label !== v.label) return false;
    if (v.type && p.paper_type !== v.type) return false;
    if (v.fulltext && p.metadata?.has_fulltext !== true) return false;
    const y = p.metadata?.year;
    if (yf !== null && !(typeof y === "number" && y >= yf)) return false;
    if (yt !== null && !(typeof y === "number" && y <= yt)) return false;
    return true;
  });
  if (v.sort === "year") out = [...out].sort((a, b) => (b.metadata?.year ?? -Infinity) - (a.metadata?.year ?? -Infinity));
  if (v.sort === "citations") out = [...out].sort((a, b) => (b.metadata?.cited_by_count ?? -1) - (a.metadata?.cited_by_count ?? -1));
  return out;
}

export function paperCard(p) {
  const m = p.metadata || {};
  const id = m.paper_id;
  const venueBits = [m.venue_name, m.venue_type ? tEnum("venue", m.venue_type) : null, m.publisher].filter(Boolean);
  const meta = [authorsText(m.authors), m.year, venueBits.join(" · ")].filter((x) => x !== "" && x !== null && x !== undefined);
  const q = p.ranking?.sjr_quartile;
  const hasCard = (state.run?.cards || []).some((c) => c.paper_id === id);
  return h("article", { class: "card paper-card", id: `paper-${id}`, tabindex: "-1" },
    h("div", { class: "paper-top" },
      h("h3", { class: "paper-title" },
        m.source_url ? h("a", { href: m.source_url, target: "_blank", rel: "noopener noreferrer" }, m.title || id) : (m.title || id)),
      labelBadge(p.label)),
    meta.length ? h("div", { class: "paper-meta" }, meta.join(" · ")) : null,
    h("div", { class: "chips", style: "gap: 6px" },
      p.selected && state.papersView.showAll ? h("span", { class: "tag tag-accent" }, icon("check", 12), t("papers.selected")) : null,
      q ? h("span", { class: "tag tag-accent", title: p.ranking.sjr_title || p.ranking.sjr_year
        ? t("papers.rankingTitle", { year: p.ranking.sjr_year ?? "", title: p.ranking.sjr_title ?? "" }) : null }, q === "Unranked" ? tEnum("quartile", q) : q) : null,
      p.paper_type ? h("span", { class: "tag" }, tEnum("ptype", p.paper_type)) : null,
      m.work_type ? h("span", { class: "tag tag-grey" }, tEnum("work", m.work_type)) : null,
      p.confidence ? h("span", { class: "tag tag-grey" }, t("papers.confidence", { c: tEnum("confidence", p.confidence) })) : null,
      m.is_oa === true ? h("span", { class: "tag tag-grey" }, t("papers.openAccess")) : null,
      m.has_fulltext === true ? h("span", { class: "tag tag-grey" }, t("papers.fulltextAvailable")) : null,
      typeof m.cited_by_count === "number" ? h("span", { class: "muted", style: "font-size: 13px" }, t("papers.citations", { n: formatNumber(m.cited_by_count) })) : null),
    p.reason ? h("p", { class: "paper-reason" }, p.reason) : null,
    m.abstract ? h("details", null, h("summary", null, t("papers.abstract")), h("p", null, m.abstract)) : null,
    h("div", { class: "paper-actions" },
      hasCard ? h("button", { type: "button", class: "btn btn-sm btn-secondary", onclick: () => showSummary(id) }, t("papers.viewSummary")) : null,
      h("button", { type: "button", class: "btn btn-sm btn-secondary", onclick: (e) => openPaperChat(id, e.currentTarget) }, icon("chat", 16), t("papers.ask"))));
}

function csvLink() {
  const runId = state.run.run_id;
  if (!MOCK) {
    return h("a", { class: "btn btn-sm", href: api.exportUrl(runId), download: `paperscout_${runId}.csv` }, icon("download", 16), t("papers.csv"));
  }
  return h("button", {
    type: "button", class: "btn btn-sm",
    onclick: () => { // mock: build a CSV from the fixture so the button works offline
      const rows = [["Paper ID", "Title", "Year", "Label", "Reason", "Paper Type"]];
      for (const s of state.run.selected || []) rows.push([s.metadata.paper_id, s.metadata.title, s.metadata.year ?? "", s.label, s.reason, s.paper_type]);
      const csv = rows.map((r) => r.map((c) => `"${String(c).replace(/"/g, '""')}"`).join(",")).join("\r\n");
      const url = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv" }));
      const a = h("a", { href: url, download: `paperscout_${runId}.csv` });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  }, icon("download", 16), t("papers.csv"));
}

export function renderPapers() {
  const v = state.papersView;
  const listBox = h("div", { class: "panel-section" });
  const countEl = h("span", { class: "muted", style: "font-size: 14px", "aria-live": "polite" });

  const set = (key, value) => {
    v[key] = value;
    renderList();
  };
  const select = (id, label, value, options, key) => [
    h("label", { for: id, class: "sr-only" }, label),
    h("select", { id, class: "sel", onchange: (e) => set(key, e.target.value) },
      options.map(([val, text]) => h("option", { value: val, selected: value === val }, text))),
  ];
  const groupSeg = h("div", { class: "seg seg-soft", role: "group", "aria-label": t("papers.groupBy") },
    ["none", "type", "venue", "quartile"].map((mode) => h("button", {
      type: "button", "aria-pressed": String(v.group === mode),
      onclick: (e) => {
        v.group = mode;
        e.currentTarget.parentElement.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === e.currentTarget)));
        renderList();
      },
    }, t(`papers.group.${mode}`))));

  const toolbar = h("div", { class: "panel-section", style: "gap: 12px" },
    h("div", { class: "toolbar" },
      h("span", { class: "toolbar-label" }, t("papers.groupBy")), groupSeg,
      h("span", { class: "grow" }),
      countEl,
      csvLink()),
    h("div", { class: "toolbar" },
      ...select("f-label", t("papers.filterLabel"), v.label, [["", t("papers.allLabels")], ...LABELS.map((l) => [l, tEnum("label", l)])], "label"),
      ...select("f-type", t("papers.filterType"), v.type, [["", t("papers.allTypes")], ...TYPES.map((x) => [x, tEnum("ptype", x)])], "type"),
      h("label", { class: "sr-only", for: "f-from" }, t("papers.yearFrom")),
      h("input", { id: "f-from", class: "num", type: "number", inputmode: "numeric", placeholder: t("papers.yearFrom"), value: v.yearFrom, min: "1900", max: "2100",
        oninput: (e) => set("yearFrom", /^\d{4}$/.test(e.target.value) || e.target.value === "" ? e.target.value : v.yearFrom) }),
      h("label", { class: "sr-only", for: "f-to" }, t("papers.yearTo")),
      h("input", { id: "f-to", class: "num", type: "number", inputmode: "numeric", placeholder: t("papers.yearTo"), value: v.yearTo, min: "1900", max: "2100",
        oninput: (e) => set("yearTo", /^\d{4}$/.test(e.target.value) || e.target.value === "" ? e.target.value : v.yearTo) }),
      ...select("f-sort", t("papers.sort"), v.sort, [["api", t("papers.sort.api")], ["year", t("papers.sort.year")], ["citations", t("papers.sort.citations")]], "sort"),
      h("label", { class: "inline" }, h("input", { type: "checkbox", checked: v.fulltext, onchange: (e) => set("fulltext", e.target.checked) }), t("papers.hasFulltext")),
      h("label", { class: "inline" }, h("input", { type: "checkbox", checked: v.showAll, onchange: (e) => set("showAll", e.target.checked) }), t("papers.showAll"))));

  function renderList() {
    clear(listBox);
    const base = basePapers();
    const shown = applyFilters(base);
    countEl.textContent = t("papers.count", { shown: shown.length, total: base.length });
    if (!shown.length) {
      listBox.append(h("div", { class: "empty" }, h("p", null, t("papers.none")),
        h("button", { type: "button", class: "btn btn-sm", onclick: () => {
          Object.assign(v, { label: "", type: "", fulltext: false, yearFrom: "", yearTo: "" });
          emit("tabs");
        } }, t("papers.resetFilters"))));
      return;
    }
    for (const [key, items] of buildGroups(shown, v.group)) {
      if (v.group !== "none") {
        listBox.append(h("h3", { class: "group-title" }, groupName(v.group, key), h("span", { class: "tag tag-grey" }, t("papers.groupCount", { n: items.length }))));
      }
      items.forEach((p) => listBox.append(paperCard(p)));
    }
    flash();
  }

  function flash() {
    const id = state.flashPaper;
    if (!id) return;
    state.flashPaper = null;
    requestAnimationFrame(() => {
      const el = document.getElementById(`paper-${id}`);
      if (!el) return;
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      el.classList.add("is-flash");
      el.focus({ preventScroll: true });
      setTimeout(() => el.classList.remove("is-flash"), 2200);
    });
  }

  renderList();
  return h("div", { class: "panel-section" }, toolbar, listBox);
}
