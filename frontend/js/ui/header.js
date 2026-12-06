// Header: brand, usage pill (GET /api/usage), VI/EN toggle, "Phiên mới".
import { newSession } from "../actions.js";
import { formatHcmTime, formatNumber, getLang, setLang, t } from "../i18n.js";
import { emit, on, state } from "../state.js";
import { clear, h, icon } from "./dom.js";

/** Gemini calls: the model /health names if usage lists it, else the totals over all models. */
function geminiUsage(usage) {
  const models = usage?.models;
  if (!models || typeof models !== "object" || !Object.keys(models).length) return null;
  const main = state.health?.model && models[state.health.model];
  const rows = main ? [main] : Object.values(models);
  const used = rows.reduce((a, r) => a + (r.used || 0), 0);
  const limits = rows.map((r) => r.limit).filter((x) => typeof x === "number");
  return { used, limit: limits.length ? limits.reduce((a, b) => a + b, 0) : null };
}

function usagePill() {
  const usage = state.usage;
  if (!usage) return null;
  const parts = [];
  const gem = geminiUsage(usage);
  let level = "";
  if (gem) {
    parts.push(gem.limit !== null ? t("usage.gemini", { used: formatNumber(gem.used), limit: formatNumber(gem.limit) })
      : t("usage.geminiNoLimit", { used: formatNumber(gem.used) }));
    if (gem.limit) level = gem.used >= gem.limit ? "is-out" : gem.used / gem.limit > 0.8 ? "is-low" : "";
  }
  const credits = usage.openalex_credits;
  if (credits && typeof credits.remaining === "number" && typeof credits.daily_credits === "number") {
    parts.push(t("usage.openalex", { remaining: formatNumber(credits.remaining), daily: formatNumber(credits.daily_credits) }));
  }
  if (!parts.length) return null;
  const titleParts = [];
  if (usage.reset_at) titleParts.push(t("usage.title", { time: formatHcmTime(usage.reset_at) }));
  if (gem && usage.models) {
    for (const [name, row] of Object.entries(usage.models)) titleParts.push(`${name}: ${row.used ?? 0}${typeof row.limit === "number" ? `/${row.limit}` : ""}`);
  }
  if (credits) titleParts.push(t("usage.creditsNote"));
  return h("span", { class: `usage-pill ${level}`, title: titleParts.join("\n") },
    h("span", { class: "usage-dot", "aria-hidden": "true" }),
    parts.join(" · "));
}

export function mountHeader(root) {
  function render() {
    clear(root);
    const lang = getLang();
    root.append(
      h("div", { class: "brand" }, icon("logo", 30), h("span", { class: "brand-name" }, t("app.title"))),
      usagePill(),
      h("div", { class: "seg", role: "group", "aria-label": t("header.lang") },
        ...["vi", "en"].map((code) => h("button", {
          type: "button", "aria-pressed": String(lang === code), lang: code,
          onclick: () => {
            if (getLang() === code) return;
            setLang(code);
            emit("lang");
          },
        }, code.toUpperCase()))),
      h("button", { type: "button", class: "btn", onclick: onNewSession }, t("header.newSession")),
    );
  }
  function onNewSession() {
    newSession();
    document.getElementById("chat-input")?.focus();
  }
  on("header", render);
  on("lang", render);
  render();
}
