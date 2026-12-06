// Shared display helpers for papers (label badges, author lists).
import { t, tEnum } from "../i18n.js";
import { h } from "./dom.js";

export const LABELS = ["Relevant", "Possibly Relevant", "Not Relevant", "Insufficient Information"];
export const LABEL_CLASS = {
  "Relevant": "tag-green", "Possibly Relevant": "tag-amber", "Not Relevant": "tag-grey", "Insufficient Information": "tag-outline",
};

export function labelBadge(label) {
  if (!label) return h("span", { class: "tag tag-outline label-badge" }, t("label.none"));
  return h("span", { class: `tag ${LABEL_CLASS[label] || "tag-grey"} label-badge` }, tEnum("label", label));
}

/** First three authors, then "và N tác giả". */
export function authorsText(authors) {
  const list = Array.isArray(authors) ? authors.filter(Boolean) : [];
  if (!list.length) return "";
  if (list.length <= 3) return list.join(", ");
  return `${list.slice(0, 3).join(", ")} ${t("papers.moreAuthors", { n: list.length - 3 })}`;
}
