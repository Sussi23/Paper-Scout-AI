// Short status messages at the bottom of the screen (announced to screen readers via aria-live).
import { h } from "./dom.js";

export function toast(text, ms = 4500) {
  const root = document.getElementById("toasts");
  if (!root) return;
  const el = h("div", { class: "toast", text });
  root.append(el);
  setTimeout(() => el.remove(), ms);
}
