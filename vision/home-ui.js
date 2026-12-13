// Home Assistant's Neighborhood Watch settings, on this page. Home Assistant describes each
// form (its own settings flows, in its own words) and this draws them; nothing about the
// settings themselves is known or kept here.
import { mountAlerts, unmountAlerts } from "./alerts-mount.js";

const root = document.getElementById("home");
const alertsHost = document.getElementById("alerts");
const KEY = "nw-page-password";
const esc = (t) => String(t ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
// Plain text with the **bold** and line breaks Home Assistant's descriptions use.
const prose = (t) => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/\n/g, "<br>");

const MENUS = [
  { id: "cameras", label: "Cameras" },
  { id: "schedule", label: "When to watch" },
  { id: "alerts_menu", label: "Alerts and people" },
  { id: "ai_menu", label: "AI and detector" },
];
let overview = null, page = null, note = "", busy = false, retry = 0;

async function ask(body) {
  const r = await fetch("home/ask", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ body, password: sessionStorage.getItem(KEY) || "" }),
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `The service answered ${r.status}`);
  return data;
}

// ---- the form fields ----------------------------------------------------------------------
let counter = 0;

function control(f, path) {
  const id = `h${++counter}`;
  const at = `data-path="${esc(path)}" data-kind="${esc(f.kind)}"`;
  const help = f.help ? `<div class="hint">${prose(f.help)}</div>` : "";
  const error = f.error ? `<div class="error" role="alert">${esc(f.error)}</div>` : "";
  const label = `<label class="label" for="${id}">${esc(f.label)}</label>`;
  const wrap = (inner) => `<div class="field">${label}${inner}${help}${error}</div>`;
  const value = f.value ?? "";
  if (f.kind === "section")
    return `<details class="fold"${f.open ? " open" : ""}><summary>${esc(f.label)}</summary>${f.fields.map((x) => control(x, `${path}.${x.name}`)).join("")}</details>`;
  if (f.kind === "boolean")
    return `<div class="field"><label class="chk"><input type="checkbox" id="${id}" ${at}${value === true ? " checked" : ""}> ${esc(f.label)}</label>${help}${error}</div>`;
  if (f.kind === "elsewhere")
    return `<div class="field"><span class="label">${esc(f.label)}</span><div class="hint">Change this one in Home Assistant. It stays as it is.</div></div>`;
  if (f.kind === "password")
    return wrap(`<input type="password" id="${id}" ${at} autocomplete="new-password" placeholder="Unchanged">`);
  if (f.kind === "number")
    return wrap(`<span class="unit"><input type="number" id="${id}" ${at} value="${esc(value)}" min="${esc(f.min ?? "")}" max="${esc(f.max ?? "")}" step="${esc(f.step ?? "any")}"> ${esc(f.unit || "")}</span>`);
  if (f.kind === "time") return wrap(`<input type="time" step="1" id="${id}" ${at} value="${esc(value)}">`);
  if (f.kind === "datetime")
    return wrap(`<input type="datetime-local" step="1" id="${id}" ${at} value="${esc(String(value).replace(" ", "T"))}">`);
  if (f.kind === "object")
    return wrap(`<textarea id="${id}" ${at} rows="3" placeholder="JSON">${esc(value ? JSON.stringify(value) : "")}</textarea>`);
  if (f.kind === "select") {
    const chosen = new Set([].concat(value === "" ? [] : value).map(String));
    const options = [...(f.options || [])];
    for (const v of chosen) if (!options.some((o) => String(o.value) === v)) options.push({ value: v, label: v });
    if (f.multiple) {
      // The chosen ones first, in their order (the AI models are tried in it).
      const order = [...chosen];
      const rank = (o) => (chosen.has(String(o.value)) ? order.indexOf(String(o.value)) : order.length);
      options.sort((a, b) => rank(a) - rank(b));
      const boxes = options.map((o) => `<label class="chk"><input type="checkbox" value="${esc(o.value)}"${chosen.has(String(o.value)) ? " checked" : ""}> ${esc(o.label)}</label>`).join("");
      return `<div class="field" role="group" aria-label="${esc(f.label)}"><span class="label">${esc(f.label)}</span><div class="picks" id="${id}" ${at} data-multiple>${boxes || `<span class="hint">Nothing to pick.</span>`}</div>${f.custom ? `<input type="text" data-extra="${esc(path)}" placeholder="Add another, then save" aria-label="Add to ${esc(f.label)}">` : ""}${help}${error}</div>`;
    }
    const list = options.map((o) => `<option value="${esc(o.value)}"${chosen.has(String(o.value)) ? " selected" : ""}>${esc(o.label)}</option>`).join("");
    if (f.custom)
      return wrap(`<input type="text" id="${id}" ${at} list="${id}-list" value="${esc(value)}"><datalist id="${id}-list">${list}</datalist>`);
    const empty = f.required && chosen.size ? "" : `<option value="">—</option>`;
    return wrap(`<select id="${id}" ${at}>${empty}${list}</select>`);
  }
  return wrap(f.multiline ? `<textarea id="${id}" ${at} rows="6">${esc(value)}</textarea>` : `<input type="text" id="${id}" ${at} value="${esc(value)}">`);
}

// What the form holds now, shaped as Home Assistant expects it (sections nested).
function collect(form) {
  const data = {};
  const put = (path, value) => {
    const keys = path.split(".");
    let at = data;
    for (const k of keys.slice(0, -1)) at = at[k] ||= {};
    at[keys.at(-1)] = value;
  };
  for (const section of form.querySelectorAll("[data-section]")) put(section.dataset.section, {});
  for (const el of form.querySelectorAll("[data-path]")) {
    const { path, kind } = el.dataset;
    if ("multiple" in el.dataset) {
      const picked = [...el.querySelectorAll("input:checked")].map((x) => x.value);
      const extra = form.querySelector(`[data-extra="${CSS.escape(path)}"]`)?.value.trim();
      put(path, extra ? [...picked, extra] : picked);
    } else if (kind === "boolean") put(path, el.checked);
    else if (el.value === "") continue; // left empty: not sent
    else if (kind === "number") put(path, Number(el.value));
    else if (kind === "datetime") put(path, el.value.replace("T", " "));
    else if (kind === "object") put(path, JSON.parse(el.value));
    else put(path, el.value);
  }
  return data;
}

const sections = (fields, base = "") =>
  fields.filter((f) => f.kind === "section").map((f) => `<span hidden data-section="${esc(base + f.name)}"></span>`).join("");

// ---- the page -----------------------------------------------------------------------------
function draw() {
  counter = 0;
  const say = note ? `<div class="hint" role="status">${esc(note)}</div>` : "";
  if (!page) {
    root.innerHTML = `${say}<div class="hint">Asking Home Assistant…</div>`;
  } else if (page.offline) {
    root.innerHTML = `<div class="hint">Home Assistant isn't connected. In Home Assistant: Neighborhood Watch → Configure → AI and detector → Local detector, and check that <b>the detector's address</b> is this page's address.</div><div class="row end"><button class="quiet" data-home>Try again</button></div>`;
  } else if (page.password) {
    root.innerHTML = `<form class="field" data-login><label class="label" for="h-pass">Password (set in Home Assistant)</label><input type="password" id="h-pass" autocomplete="current-password">${page.error ? `<div class="error" role="alert">${esc(page.error)}</div>` : ""}<div class="row end"><button>Open settings</button></div></form>`;
  } else if (page.menu) {
    root.innerHTML = `<h3>${esc(page.title)}</h3><div class="hint">${prose(page.description)}</div><div class="choices">${page.menu.map((m) => `<button class="quiet" data-choice="${esc(m.id)}">${esc(m.label)}</button>`).join("")}</div><div class="row end"><button class="quiet" data-home>Back</button></div>`;
  } else if (page.form) {
    root.innerHTML = `<h3>${esc(page.title)}</h3><div class="hint">${prose(page.description)}</div>${say}<form data-form>${sections(page.form)}${page.form.map((f) => control(f, f.name)).join("")}${page.error ? `<div class="error" role="alert">${esc(page.error)}</div>` : ""}<div class="row end"><button type="button" class="quiet" data-home>Cancel</button><button>Save</button></div></form>`;
  } else if (overview) {
    const animals = overview.animals.map((a) => `<div class="line"><b>${esc(a.name)}</b><span><button class="quiet" data-remove="${esc(a.id)}" data-name="${esc(a.name)}">Remove</button><button class="quiet" data-animal="${esc(a.id)}">Edit</button></span></div>`).join("");
    const switches = overview.switches.map((s) => `<label class="line"><span>${esc(s.name)}</span><input type="checkbox" data-switch="${esc(s.entity_id)}"${s.on ? " checked" : ""}></label>`).join("");
    root.innerHTML = `${say}<div class="choices">${MENUS.map((m) => `<button class="quiet" data-menu="${m.id}">${m.label}</button>`).join("")}</div>
      <h3>Animals</h3>${animals || `<div class="hint">None added yet.</div>`}<div class="row end"><button data-animal="">Add animal</button></div>
      <details class="fold"><summary>Switches (alerts, critical alerts, missing mode)</summary>${switches}</details>`;
  } else {
    root.innerHTML = `${page.error ? `<div class="error" role="alert">${esc(page.error)}</div>` : ""}<div class="row end"><button class="quiet" data-home>Try again</button></div>`;
  }
}

// One request at a time; what comes back decides what is shown.
async function go(body, { keep = false } = {}) {
  if (busy) return;
  busy = true;
  root.setAttribute("aria-busy", "true");
  for (const b of root.querySelectorAll("button")) b.disabled = true;
  try {
    const got = await ask(body);
    if (got.overview) {
      overview = got.overview;
      page = { home: true };
    } else if (got.done) {
      note = got.message || "";
      busy = false;
      return go({ kind: "overview" });
    } else if (got.invalid && keep) {
      page = { ...page, error: got.invalid };
    } else if (got.expired) {
      note = got.error;
      busy = false;
      return go({ kind: "overview" });
    } else {
      page = got;
    }
  } catch (err) {
    page = { error: err.message };
  } finally {
    busy = false;
    root.removeAttribute("aria-busy");
  }
  draw();
  showAlerts();
}

// The Alerts card: the same tab as Home Assistant's sidebar page, once this page may manage it.
function showAlerts() {
  if (overview) {
    return mountAlerts(alertsHost, ask, async () => {
      window.showCard(root.closest("section"));
      if (page?.flow_id) home();
      const opened = await ask({ kind: "start", flow: "options" }).catch((err) => ({ error: err.message }));
      if (opened.flow_id) await go({ kind: "step", flow_id: opened.flow_id, choice: "alerts_menu" });
    });
  }
  // Not connected (Home Assistant restarting, say): ask again by itself until it is.
  clearTimeout(retry);
  if (page?.offline) retry = setTimeout(() => page?.offline && !busy && go({ kind: "overview" }), 10000);
  const why = page?.offline
    ? "Home Assistant isn't connected. Trying again every few seconds. More under Home Assistant settings."
    : page?.password
      ? "Enter the password under Home Assistant settings."
      : page?.error || "Asking Home Assistant…";
  unmountAlerts(alertsHost, esc(why));
}

function home() {
  if (page?.flow_id) ask({ kind: "close", flow_id: page.flow_id }).catch(() => {});
  note = "";
  go({ kind: "overview" });
}

root.addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b || b.type === "submit" && b.closest("form")) return;
  const d = b.dataset;
  if ("home" in d) return home();
  if (d.menu) {
    // The settings menu is Home Assistant's own: open it, then take the choice.
    note = "";
    if (busy) return;
    const opened = await ask({ kind: "start", flow: "options" }).catch((err) => ({ error: err.message }));
    if (!opened.flow_id) {
      page = opened;
      return draw();
    }
    return go({ kind: "step", flow_id: opened.flow_id, choice: d.menu });
  }
  if (d.choice) return go({ kind: "step", flow_id: page.flow_id, choice: d.choice });
  if ("animal" in d) {
    note = "";
    return go({ kind: "start", flow: "animal", animal: d.animal || null });
  }
  if (d.remove && confirm(`Remove ${d.name}? Its tracking and sensors go too.`)) return go({ kind: "remove_animal", animal: d.remove });
});

root.addEventListener("change", (e) => {
  const entity = e.target.dataset?.switch;
  if (entity) go({ kind: "switch", entity_id: entity, on: e.target.checked });
});

root.addEventListener("submit", (e) => {
  e.preventDefault();
  if (e.target.matches("[data-login]")) {
    sessionStorage.setItem(KEY, root.querySelector("#h-pass").value);
    return go({ kind: "overview" });
  }
  let data;
  try {
    data = collect(e.target);
  } catch (err) {
    page = { ...page, error: `Check the JSON field: ${err.message}` };
    return draw();
  }
  // What was typed stays on screen if Home Assistant refuses it.
  const keep = (fields, values) => fields.map((f) => f.kind === "section" ? { ...f, open: true, fields: keep(f.fields, values?.[f.name]) } : f.kind === "password" ? f : { ...f, value: values?.[f.name] ?? "" });
  page = { ...page, form: keep(page.form, data), error: "" };
  go({ kind: "step", flow_id: page.flow_id, data }, { keep: true });
});

// Asked only once the card is on screen, so the page costs Home Assistant nothing until used.
new IntersectionObserver((seen, watcher) => {
  if (!seen.some((s) => s.isIntersecting)) return;
  watcher.disconnect();
  go({ kind: "overview" });
}).observe(root.closest("section"));
alertsObserver();

function alertsObserver() {
  // The Alerts card is above this one: seeing it asks too.
  new IntersectionObserver((seen, watcher) => {
    if (!seen.some((s) => s.isIntersecting)) return;
    watcher.disconnect();
    if (!overview && !busy) go({ kind: "overview" });
  }).observe(alertsHost.closest("section"));
}
