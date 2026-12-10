// Incident list and incident detail. Every value from the API goes in as text.
import { el, mount, button } from "../dom.js";
import { api } from "./api.js";

const ACTIVE = new Set(["PENDING", "INVESTIGATING", "POLICY_DECIDED", "REHEARSING",
  "AWAITING_APPROVAL", "REMEDIATING", "VERIFYING"]);

function pill(state) {
  return el("span", { cls: `v2-pill ${state}`, text: state });
}

function dl(rows) {
  const list = el("dl", { cls: "v2-dl" });
  for (const [label, value] of rows) {
    list.append(el("dt", { text: label }));
    const dd = el("dd");
    if (value instanceof Node) dd.append(value);
    else dd.textContent = value === null || value === undefined || value === "" ? "—" : String(value);
    list.append(dd);
  }
  return list;
}

function items(list, render) {
  if (!list || !list.length) return el("p", { cls: "muted", text: "None." });
  return el("ul", { cls: "v2-list" }, list.map((x) => el("li", { text: render(x) })));
}

export async function renderIncidentList(root, go) {
  const rows = await api.incidents();
  const body = rows.length ? el("table", {}, [
    el("thead", {}, [el("tr", {}, ["Incident", "State", "Env", "Problem", "Root cause", "Opened"]
      .map((h) => el("th", { text: h })))]),
    el("tbody", {}, rows.map((r) => el("tr", {}, [
      el("td", {}, [el("a", { text: r.incident_id, attrs: { href: `#incident/${r.incident_id}` } })]),
      el("td", {}, [pill(r.state)]),
      el("td", { text: r.env }),
      el("td", { text: r.problem }),
      el("td", { text: r.root_cause || "—" }),
      el("td", { cls: "mono", text: r.opened_at }),
    ]))),
  ]) : el("p", { cls: "muted", text: "No incidents yet. Use Ask to open one." });
  mount(root, el("section", { cls: "v2-card" }, [el("h2", { text: "Incidents" }), body]));
}

export async function renderIncident(root, id, refresh) {
  const inc = await api.incident(id);
  const f = inc.findings || {};
  const fix = inc.fix_proposal;
  const usage = f.usage || {};
  const sections = [];

  sections.push(el("section", { cls: "v2-card" }, [
    el("h2", {}, [document.createTextNode(`Incident ${inc.id} `), pill(inc.state)]),
    dl([["Problem", inc.problem_description], ["Environment", inc.env],
      ["Services mentioned", (inc.services || []).join(", ")], ["Opened", inc.opened_at],
      ["Origin", inc.origin], ["Failure", inc.failure_reason], ["Aborted", inc.abort_reason],
      ["Escalation", inc.escalation]]),
  ]));

  sections.push(el("section", { cls: "v2-card" }, [
    el("h2", { text: "Findings" }),
    f.summary ? dl([["Summary", f.summary], ["Root cause", f.root_cause],
      ["Confidence", f.confidence], ["Investigator", f.investigator],
      ["Customer impact", f.customer_impact], ["No fault found", f.no_fault_found ? "yes" : "no"],
      ["Needs a human", f.escalate_to_human ? "yes" : "no"],
      ["Triggering change", f.triggering_change ? `${f.triggering_change.type} ${f.triggering_change.ref || ""}` : ""]])
      : el("p", { cls: "muted", text: ACTIVE.has(inc.state) ? "Investigating…" : "No findings." }),
    el("h3", { text: "Evidence" }),
    items(f.evidence, (e) => `[${e.call_id}] ${e.tool}: ${e.fact}`),
    el("h3", { text: "Ruled out" }),
    items(f.ruled_out, (r) => `${r.hypothesis}: ${r.why}`),
    el("h3", { text: "Notes" }),
    items(f.notes, (n) => n),
    el("h3", { text: "Tool calls" }),
    items(inc.tool_trace, (t) => `${t.call_id} ${t.tool} ${JSON.stringify(t.args)} → ` +
      `${t.error_code ? "error " + t.error_code : t.item_count + " item(s)"} (${t.duration_ms} ms)`),
    el("h3", { text: "LLM usage" }),
    el("p", { cls: "mono", text: usage.requests ? `${usage.model}: ${usage.requests} request(s), ` +
      `input ${usage.input_tokens}, output ${usage.output_tokens}, cache read ` +
      `${usage.cache_read_input_tokens}, cache write ${usage.cache_creation_input_tokens}, ` +
      `${usage.tool_calls} tool call(s), ${usage.seconds} s` : "No LLM requests." }),
  ]));

  const fixCard = [el("h2", { text: "Proposed fix" })];
  if (fix) {
    fixCard.push(dl([["Action", `${fix.action} on ${fix.service} in ${fix.env}`],
      ["Parameters", JSON.stringify(fix.params)], ["Why", fix.rationale], ["Undo", fix.undo_plan],
      ["Exact call", `${fix.call.service}:${fix.call.operation} ${JSON.stringify(fix.call.params)}`],
      ["Grounded in", (fix.grounding || []).join(", ")],
      ["Policy", inc.policy ? `${inc.policy.decision} (${inc.policy.reasons.join("; ")})` : ""],
      ["Rehearsal", `${inc.rehearsal.status}: ${inc.rehearsal.reason}`]]));
  } else {
    fixCard.push(el("p", { cls: "muted", text: inc.escalation || "No fix proposed." }));
  }
  const approval = inc.approval;
  if (approval) {
    fixCard.push(el("h3", { text: "Approval" }));
    fixCard.push(dl([["Request", approval.request_id], ["Status", approval.status],
      ["Expires", approval.expires_at], ["Decided by", approval.decided_by]]));
    if (approval.status === "pending" && inc.state === "AWAITING_APPROVAL") {
      const error = el("span", { cls: "v2-error" });
      const act = (fn) => async () => {
        try { await fn(approval.request_id); refresh(); } catch (e) { error.textContent = e.message; }
      };
      fixCard.push(el("div", { cls: "v2-row" }, [
        button("Approve this fix", act(api.approve), "ok"),
        button("Reject", act(api.reject), "quiet"), error]));
    }
  }
  sections.push(el("section", { cls: "v2-card" }, fixCard));

  sections.push(el("section", { cls: "v2-card" }, [
    el("h2", { text: "Execution and verification" }),
    inc.remediation_result ? dl([["Status", inc.remediation_result.status],
      ["Detail", inc.remediation_result.detail || inc.remediation_result.error]])
      : el("p", { cls: "muted", text: "Nothing executed." }),
    el("h3", { text: "Recovery checks" }),
    inc.verification && inc.verification.length ? el("ul", { cls: "v2-list" }, inc.verification.map((c) =>
      el("li", {}, [el("span", { cls: c.passed ? "pass" : "fail", text: c.passed ? "PASS " : "FAIL " }),
        document.createTextNode(`${c.name}: ${c.detail}`)]))) : el("p", { cls: "muted", text: "Not run." }),
  ]));

  sections.push(el("section", { cls: "v2-card" }, [
    el("h2", { text: "Timeline" }),
    items(inc.timeline, (e) => `${e.at}  ${e.state}  ${e.note || ""}`),
  ]));
  if (inc.postmortem) {
    sections.push(el("section", { cls: "v2-card" }, [
      el("h2", { text: "Postmortem" }), el("pre", { text: inc.postmortem })]));
  }
  mount(root, ...sections);
  return ACTIVE.has(inc.state);
}
