// Ask view: describe a problem in plain words, pick services and an environment.
import { el, mount, button } from "../dom.js";
import { api } from "./api.js";

export function renderAsk(root, config, go) {
  const envs = Object.keys(config.environments || {});
  const problem = el("textarea", { attrs: { id: "problem", maxlength: "4000",
    placeholder: "e.g. Checkout keeps failing since 10 AM, browsing works." } });
  const envSelect = el("select", { attrs: { id: "env" } },
    envs.map((name) => el("option", { text: `${name}${config.environments[name].prod ? " (prod)" : ""}`,
      attrs: name === config.default_env ? { value: name, selected: "selected" } : { value: name } })));
  const servicesBox = el("div", { cls: "v2-services" });
  const error = el("p", { cls: "v2-error" });

  function drawServices() {
    const env = config.environments[envSelect.value] || { services: [] };
    mount(servicesBox, ...env.services.map((s) => el("label", {}, [
      el("input", { attrs: { type: "checkbox", value: s } }), document.createTextNode(s)])));
  }
  envSelect.addEventListener("change", drawServices);
  drawServices();

  const submit = button("Investigate", async () => {
    error.textContent = "";
    const text = problem.value.trim();
    if (!text) { error.textContent = "Describe the problem first."; return; }
    const services = [...servicesBox.querySelectorAll("input:checked")].map((i) => i.value);
    submit.disabled = true;
    try {
      const res = await api.ask(text, services, envSelect.value || null);
      go(`#incident/${res.incident_id}`);
    } catch (e) {
      error.textContent = e.message;
    } finally {
      submit.disabled = false;
    }
  }, "primary");

  mount(root, el("section", { cls: "v2-card" }, [
    el("h2", { text: "What is wrong?" }),
    el("p", { cls: "muted", text: "Chaos-Pilot reads data only while it investigates. Any fix it " +
      "proposes needs your approval here before anything changes." }),
    problem,
    el("div", { cls: "v2-row" }, [el("label", { text: "Environment " }), envSelect]),
    el("div", {}, [el("span", { cls: "muted", text: "Services the reporter mentions (optional):" }),
      servicesBox]),
    el("div", { cls: "v2-row" }, [submit, error]),
  ]));
}
