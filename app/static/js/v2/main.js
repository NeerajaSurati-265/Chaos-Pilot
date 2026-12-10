// v2 dashboard entry: hash routing (#ask, #incidents, #incident/<id>, #approvals), polling,
// kill switch and the demo banner.
import { el, mount, button } from "../dom.js";
import { api } from "./api.js";
import { renderAsk } from "./ask.js";
import { renderIncident, renderIncidentList } from "./incident.js";
import { renderApprovals } from "./approvals.js";

const view = document.getElementById("v2-view");
const banner = document.getElementById("v2-banner");
const status = document.getElementById("v2-status");
const count = document.getElementById("approval-count");
let config = null;
let timer = null;

function go(hash) {
  if (location.hash === hash) route(); else location.hash = hash;
}

function poll(fn, ms) {
  clearTimeout(timer);
  timer = setTimeout(fn, ms);
}

async function drawStatus() {
  const ks = await api.killSwitch();
  const label = el("span", { cls: ks.engaged ? "fail" : "muted",
    text: ks.engaged ? `Kill switch ENGAGED: ${ks.reason || ""}` : "Kill switch released" });
  const toggle = ks.engaged
    ? button("Release", async () => { await api.release(); drawStatus(); }, "quiet")
    : button("Stop everything", async () => { await api.engage("stopped from the v2 dashboard"); drawStatus(); }, "primary");
  mount(status, label, toggle);
  try {
    const pending = (await api.approvals()).length;
    count.textContent = pending ? String(pending) : "";
  } catch {
    count.textContent = "!";
  }
}

async function route() {
  clearTimeout(timer);
  const hash = location.hash || "#ask";
  for (const a of document.querySelectorAll(".v2-nav a")) {
    a.classList.toggle("active", hash.startsWith(a.getAttribute("href")));
  }
  try {
    if (hash.startsWith("#incident/")) {
      const id = decodeURIComponent(hash.slice("#incident/".length));
      const active = await renderIncident(view, id, route);
      if (active) poll(route, 2000);
    } else if (hash === "#incidents") {
      await renderIncidentList(view, go);
      poll(route, 5000);
    } else if (hash === "#approvals") {
      await renderApprovals(view, route);
      poll(route, 5000);
    } else {
      renderAsk(view, config, go);
    }
  } catch (e) {
    mount(view, el("section", { cls: "v2-card" }, [el("p", { cls: "v2-error", text: e.message })]));
  }
  drawStatus().catch(() => {});
}

async function start() {
  config = await api.config();
  const notes = [];
  if (config.backend === "demo") {
    notes.push(el("div", { cls: "v2-banner demo",
      text: "Demo data: canned investigation and fake AWS. Nothing real is read or changed." }));
  }
  if (config.dry_run) {
    notes.push(el("div", { cls: "v2-banner danger",
      text: "Dry-run mode: fixes are recorded in the audit log, never executed." }));
  }
  mount(banner, ...notes);
  window.addEventListener("hashchange", route);
  route();
}

start().catch((e) => mount(view, el("p", { cls: "v2-error", text: e.message })));
