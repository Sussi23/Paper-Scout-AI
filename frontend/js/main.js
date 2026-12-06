// Entry point: mounts the UI, wakes the server, restores the saved session.
import { checkHealth, refreshUsage, restore } from "./actions.js";
import { MOCK } from "./api.js";
import { getLang, setLang, t } from "./i18n.js";
import { on } from "./state.js";
import { clear, h } from "./ui/dom.js";
import { mountChat } from "./ui/chat.js";
import { mountHeader } from "./ui/header.js";
import { mountResults } from "./ui/results.js";

function wakeBanner(el) {
  return {
    show(text) {
      el.className = "wake-banner";
      clear(el).append(h("span", null, text));
      el.hidden = false;
    },
    error(text, retry) {
      el.className = "wake-banner is-error";
      clear(el).append(h("span", null, text), h("button", { type: "button", class: "btn btn-sm", onclick: () => { this.show(t("wake.slow")); retry(); } }, t("common.retry")));
      el.hidden = false;
    },
    hide() {
      el.hidden = true;
    },
  };
}

function renderStaticText() {
  const banner = document.getElementById("mock-banner");
  banner.hidden = !MOCK;
  banner.textContent = t("mock.banner");
  const skip = document.querySelector(".skip-link");
  if (skip) skip.textContent = t("chat.inputLabel");
}

setLang(getLang());
renderStaticText();
on("lang", renderStaticText);
mountHeader(document.getElementById("header"));
mountChat(document.getElementById("chat"));
mountResults(document.getElementById("results"), document.getElementById("results-fab"));

const banner = wakeBanner(document.getElementById("wake-banner"));
// Restore only after the server is awake, so a cold start does not time out the session request.
checkHealth(banner, () => {
  refreshUsage();
  restore();
});
