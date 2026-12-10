// Approvals view: pending requests (from the dashboard, the MCP server or the CLI) with expiry.
import { el, mount, button } from "../dom.js";
import { api } from "./api.js";

export async function renderApprovals(root, refresh) {
  const error = el("p", { cls: "v2-error" });
  let rows = [];
  try {
    rows = await api.approvals(true);
  } catch (e) {
    error.textContent = e.message;
  }
  const act = (fn, id) => async () => {
    try { await fn(id); refresh(); } catch (e) { error.textContent = e.message; }
  };
  const table = rows.length ? el("table", {}, [
    el("thead", {}, [el("tr", {}, ["Request", "What", "Status", "Expires", "Decided by", ""]
      .map((h) => el("th", { text: h })))]),
    el("tbody", {}, rows.map((r) => el("tr", {}, [
      el("td", { cls: "mono", text: r.request_id }),
      el("td", {}, [document.createTextNode(r.summary + " "),
        r.incident_id ? el("a", { text: "open incident", attrs: { href: `#incident/${r.incident_id}` } }) : null]),
      el("td", { text: r.status }),
      el("td", { cls: "mono", text: r.status === "approved" ? r.approval_expires_at : r.expires_at }),
      el("td", { text: r.decided_by || "—" }),
      el("td", {}, r.status === "pending" ? [button("Approve", act(api.approve, r.request_id), "ok"),
        document.createTextNode(" "), button("Reject", act(api.reject, r.request_id), "quiet")] : []),
    ]))),
  ]) : el("p", { cls: "muted", text: "No approval requests." });
  mount(root, el("section", { cls: "v2-card" }, [
    el("h2", { text: "Approvals" }),
    el("p", { cls: "muted", text: "Approving lets the exact planned call run once, within its " +
      "expiry. Nothing is handed to the AI: the next call for that same fix uses it." }),
    error, table]));
  return rows.filter((r) => r.status === "pending").length;
}
