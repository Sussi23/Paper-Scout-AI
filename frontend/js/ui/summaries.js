// "Tóm tắt" tab: fulltext_stats line and one card per paper with six fields and their evidence quotes.
import { highlightPaper } from "../actions.js";
import { t, tEnum, tReason } from "../i18n.js";
import { runPapers, state } from "../state.js";
import { h, icon } from "./dom.js";
import { labelBadge } from "./format.js";

const FIELDS = ["problem", "technique", "results", "compared_against", "data", "limitations"];

function statsLine(stats, cards) {
  if (!stats) return null;
  if (!stats.enabled) return h("div", { class: "stat-line" }, t("cards.statsDisabled"));
  const read = (stats.fetched || 0) + (stats.cached || 0);
  const total = read + (stats.fallback || 0) || cards.length;
  const reasons = Object.entries(stats.reasons || {}).filter(([, n]) => n > 0)
    .map(([code, n]) => `${tReason(code)} × ${n}`);
  return h("div", { class: "stat-line" },
    h("span", null, t("cards.stats", { read, total })),
    reasons.length ? h("span", { class: "sub" }, t("cards.reasons", { list: reasons.join(", ") })) : null);
}

function fieldView(name, f, paperId) {
  const value = f && typeof f === "object" ? f : { text: "not_stated", verified: null };
  let body;
  if (value.text === "not_stated") {
    body = h("div", { class: "value is-missing" }, t("cards.notStated"));
  } else if (value.verified === false) {
    body = h("div", { class: "value is-unverified", title: t("cards.unverified") },
      icon("warn", 15), h("span", null, value.text || t("cards.unverified"), h("span", { class: "sr-only" }, ` (${t("cards.unverified")})`)));
  } else {
    body = h("div", { class: "value" }, value.text || "");
  }
  const quoteId = `q-${paperId}-${name}`;
  const hasQuote = value.text !== "not_stated" && value.evidence_quote;
  const quote = hasQuote ? h("blockquote", { class: "evidence", id: quoteId, hidden: true }, value.evidence_quote) : null;
  const toggle = hasQuote ? h("button", {
    type: "button", class: "link-btn", "aria-expanded": "false", "aria-controls": quoteId,
    onclick: (e) => {
      const open = quote.hidden;
      quote.hidden = !open;
      e.currentTarget.setAttribute("aria-expanded", String(open));
      e.currentTarget.lastChild.textContent = open ? t("cards.hideQuote") : t("cards.quote");
    },
  }, icon("quote", 14), h("span", null, t("cards.quote"))) : null;
  return h("div", { class: "sum-field" }, h("p", { class: "kicker" }, t(`cards.${name}`)), body, toggle, quote);
}

function sourceBadge(card) {
  const cls = card.source === "fulltext" ? "tag-green" : card.source === "abstract" ? "tag-grey" : "tag-outline";
  return h("span", { class: `tag ${cls}`, title: card.fallback_reason ? tReason(card.fallback_reason) : null }, tEnum("cards.source", card.source));
}

export function renderSummaries() {
  const run = state.run;
  const papers = runPapers();
  const cards = run.cards || [];
  const byId = new Map(cards.map((c) => [c.paper_id, c]));
  const order = run.selected_ids || (run.selected || []).map((s) => s.metadata.paper_id);
  const box = h("div", { class: "panel-section" }, statsLine(run.fulltext_stats, cards));
  if (!cards.length && !order.length) {
    box.append(h("div", { class: "empty" }, h("p", null, t("cards.empty"))));
    return box;
  }
  for (const id of order) {
    const p = papers.get(id);
    const card = byId.get(id);
    const title = p?.metadata?.title || id;
    const head = h("div", { class: "paper-top" },
      h("h3", { class: "sum-title" }, title),
      card ? sourceBadge(card) : null,
      p ? labelBadge(p.label) : null);
    let content;
    if (!card || card.source === "none") {
      const reason = card?.fallback_reason ? tReason(card.fallback_reason) : (order.indexOf(id) >= 15 ? t("cards.noCardLimit") : null);
      content = h("div", { class: "note note-grey" }, icon("info"), h("span", null, t("cards.noCard"), reason ? ` ${reason}` : ""));
    } else {
      content = h("div", { class: "sum-fields" }, FIELDS.map((f) => fieldView(f, card[f], id)));
    }
    box.append(h("article", { class: "card sum-card", id: `card-${id}`, tabindex: "-1" },
      head, content,
      h("div", null, h("button", { type: "button", class: "link-btn", onclick: () => highlightPaper(id) }, t("cards.openPaper")))));
  }
  const flashId = state.flashCard;
  if (flashId) {
    state.flashCard = null;
    requestAnimationFrame(() => {
      const el = document.getElementById(`card-${flashId}`);
      if (!el) return;
      el.scrollIntoView({ block: "start", behavior: "smooth" });
      el.classList.add("is-flash");
      el.focus({ preventScroll: true });
      setTimeout(() => el.classList.remove("is-flash"), 2200);
    });
  }
  return box;
}
