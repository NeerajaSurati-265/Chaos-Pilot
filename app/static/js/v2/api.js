// Thin fetch helpers for the v2 API. Errors carry the server's detail text.
async function handle(response) {
  let body = null;
  try { body = await response.json(); } catch { body = null; }
  if (!response.ok) {
    const detail = body && body.detail ? body.detail : `${response.status} ${response.statusText}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return body;
}

export async function getJSON(path) {
  return handle(await fetch(path, { headers: { Accept: "application/json" } }));
}

export async function postJSON(path, data) {
  return handle(await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: data === undefined ? undefined : JSON.stringify(data),
  }));
}

export const api = {
  config: () => getJSON("/api/v2/config"),
  ask: (problem, services, env) => postJSON("/api/incidents", { problem, services, env }),
  incidents: () => getJSON("/api/incidents"),
  incident: (id) => getJSON(`/api/incidents/${encodeURIComponent(id)}`),
  approvals: (all = false) => getJSON(`/api/approvals${all ? "?all=true" : ""}`),
  approve: (id) => postJSON(`/api/approvals/${encodeURIComponent(id)}/approve`),
  reject: (id) => postJSON(`/api/approvals/${encodeURIComponent(id)}/reject`),
  killSwitch: () => getJSON("/kill-switch"),
  engage: (reason) => postJSON(`/kill-switch/engage?reason=${encodeURIComponent(reason)}`),
  release: () => postJSON("/kill-switch/release"),
};
