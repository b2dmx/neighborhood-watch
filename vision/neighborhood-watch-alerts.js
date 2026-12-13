// The sidebar page's Alerts tab: one line with the person (a circle that opens the list of
// people), then Settings and Alerts. Settings is that person's own: their phone, whether
// they get critical alerts, quiet places and hours. Alerts is the alert list:
// what, where and how, with a switch for whether this person gets each one.

const DOMAIN = "neighborhood_watch";
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const errText = (err) => err?.body?.message || err?.message || String(err);
const BACK = "M20,11V13H8L13.5,18.5L12.08,19.92L4.16,12L12.08,4.08L13.5,5.5L8,11H20Z";
const CHECK = "M9,20.42L2.79,14.21L5.62,11.38L9,14.77L18.88,4.88L21.71,7.71L9,20.42Z";
const PLUS = "M19,13H13V19H11V13H5V11H11V5H13V11H19V13Z";
const EVERY = "*";
// How sure the AI has to be, as the same dots the notifications show.
export const SURE = [
  ["low", "●○○", "Any"],
  ["medium", "●●○", "Fairly"],
  ["high", "●●●", "Very"],
];
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]; // 0 = Monday, as stored
// "9 PM" / "9:30 PM" from "21:30:00".
const clockText = (t) => {
  const [h, m] = String(t || "").split(":").map(Number);
  return `${h % 12 || 12}${m ? `:${String(m).padStart(2, "0")}` : ""} ${h < 12 ? "AM" : "PM"}`;
};
// Days as words: none stored means every day.
const daysText = (days) => {
  if (!days?.length || days.length === 7) return "";
  const run = days.every((d, i) => i === 0 || d === days[i - 1] + 1);
  return run && days.length > 2 ? `${DAYS[days[0]]}–${DAYS[days[days.length - 1]]}` : days.map((d) => DAYS[d]).join(", ");
};
// When an alert is on, for its row: "" when always.
const whenText = (a) => [a.start && a.end ? `${clockText(a.start)}–${clockText(a.end)}` : "", daysText(a.days)].filter(Boolean).join(", ");
// Day buttons: all pressed while none are stored (every day).
const dayPicks = (days, attr) =>
  `<div class="picks days" role="group" aria-label="Days">${DAYS.map(
    (d, i) => `<button class="pick day" ${attr}="${i}" aria-pressed="${!days?.length || days.includes(i)}">${d}</button>`
  ).join("")}</div>`;
// One day toggled: [] again once all seven are on; null if that would leave none.
const toggleDay = (days, day) => {
  const all = days?.length ? days : [0, 1, 2, 3, 4, 5, 6];
  const next = all.includes(day) ? all.filter((d) => d !== day) : [...all, day].sort();
  if (!next.length) return null;
  return next.length === 7 ? [] : next;
};
const GROUP_TITLES = { group: "Groups", animal: "Named animals", wildlife: "Wildlife", other: "Everything else" };
const VIEW_KEY = "neighborhood-watch-alerts-view";

export const STYLE = `
  .al-top { display: flex; align-items: center; gap: 12px; margin: 0 4px 16px; position: relative; }
  .who {
    width: 48px; height: 48px; border-radius: 50%; border: 0; padding: 0; flex: none; cursor: pointer; overflow: hidden;
    background: var(--nw-chip); color: var(--primary-text-color); font: inherit; font-size: 18px; font-weight: 500;
    display: grid; place-items: center; box-shadow: 0 0 0 2px var(--card-background-color), 0 0 0 4px var(--nw-who, var(--nw-accent));
  }
  .who img, .who-menu img { width: 100%; height: 100%; object-fit: cover; }
  .al-tabs { flex: 1; display: flex; border: 1px solid var(--nw-line); border-radius: 99px; overflow: hidden; min-width: 0; }
  .al-tabs button {
    flex: 1; font: inherit; font-size: 14px; font-weight: 500; min-height: 44px; border: 0; background: none;
    color: inherit; cursor: pointer;
  }
  .al-tabs button + button { border-left: 1px solid var(--nw-line); }
  .al-tabs button[aria-selected=true] { background: var(--nw-accent); color: var(--nw-on-accent); }
  .who-menu {
    position: absolute; top: 56px; left: 0; z-index: 3; min-width: 240px; max-width: calc(100vw - 48px);
    background: var(--card-background-color); border: 1px solid var(--nw-line); border-radius: 16px; padding: 6px;
    box-shadow: 0 6px 24px rgba(0, 0, 0, .25);
  }
  .who-menu button {
    display: flex; align-items: center; gap: 12px; width: 100%; min-height: 48px; padding: 6px 10px; border: 0;
    border-radius: 10px; background: none; font: inherit; font-size: 14px; color: inherit; text-align: left; cursor: pointer;
  }
  .who-menu button:hover, .who-menu button[aria-checked=true] { background: var(--nw-chip); }
  .who-menu .pic {
    width: 32px; height: 32px; border-radius: 50%; background: var(--nw-chip); overflow: hidden; flex: none;
    display: grid; place-items: center; font-weight: 500;
  }
  .who-menu .name { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .who-menu hr { border: 0; border-top: 1px solid var(--nw-line); margin: 6px 4px; }
  .who-menu .sub { color: var(--secondary-text-color); font-size: 13px; }
  .al-row { display: flex; align-items: center; gap: 12px; padding: 0 16px 0 0; }
  .al-row .item { flex: 1; min-width: 0; }
  .al-row.plain { padding: 12px 16px; min-height: 64px; }
  .al-row .text { flex: 1; min-width: 0; }
  .al-row .name { font-weight: 500; overflow-wrap: anywhere; }
  .al-row .sub { color: var(--secondary-text-color); font-size: 13px; overflow-wrap: anywhere; }
  /* The switches' tap area: 46 px, though they draw at 26. */
  .al-row .switch input, .al-edit .switch input, .al-set .switch input {
    top: -10px; left: -10px; width: calc(100% + 20px); height: calc(100% + 20px);
  }
  #al-back { min-height: 44px; }
  .rings { color: var(--nw-bad); }
  .dots { letter-spacing: 2px; white-space: nowrap; }
  .al-foot { display: flex; justify-content: flex-end; gap: 8px; flex-wrap: wrap; margin: 0 4px 24px; }
  .al-foot .left { margin-right: auto; }
  .al-foot .btn, .al-edit .btn { min-height: 44px; }
  .btn svg { width: 18px; height: 18px; fill: currentColor; }
  .picks { display: flex; flex-wrap: wrap; gap: 8px; }
  .pick {
    font: inherit; font-size: 14px; min-height: 40px; padding: 6px 14px; border-radius: 99px; cursor: pointer;
    border: 1px solid var(--nw-line); background: none; color: inherit;
  }
  .pick[aria-pressed=true] { background: var(--nw-accent); color: var(--nw-on-accent); border-color: transparent; }
  .al-edit .toggle, .al-set .toggle { font-size: 14px; }
  .al-set h4 { font-size: 13px; font-weight: 500; color: var(--secondary-text-color); margin: 18px 0 8px; }
  .al-edit h4 { font-size: 15px; font-weight: 500; margin: 22px 0 8px; }
  .al-edit .al-more { margin-top: 22px; }
  .al-set .al-more .field:first-of-type { margin-top: 8px; }
  .al-more summary { min-height: 44px; display: flex; align-items: center; cursor: pointer; font-size: 14px; font-weight: 500; color: var(--nw-accent, var(--primary-color)); }
  .al-edit h4:first-child { margin-top: 0; }
  .al-edit .seg label, .al-set .seg label { min-height: 40px; display: inline-flex; align-items: center; gap: 6px; }
  .al-set input[type=text], .al-set input[type=time], .al-set select {
    font: inherit; font-size: 14px; color: var(--primary-text-color); background: var(--card-background-color);
    border: 1px solid var(--nw-line); border-radius: 10px; padding: 8px 10px; min-height: 40px; max-width: 100%;
  }
  .al-set .toggle + .toggle, .al-set .toggle + .field, .al-set .field + .toggle, .al-set .field + .field {
    margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--nw-line);
  }
  .field .label { display: block; font-size: 14px; color: var(--primary-text-color); margin-bottom: 8px; }
  .field .group { gap: 8px; }
  .hours { display: grid; gap: 14px; }
  .pick.day { min-width: 48px; padding: 6px 8px; }
  .days { gap: 6px; margin-top: 8px; }
  .al-edit input[type=time] {
    font: inherit; font-size: 14px; color: var(--primary-text-color); background: var(--card-background-color);
    border: 1px solid var(--nw-line); border-radius: 10px; padding: 8px 10px; min-height: 40px;
  }
  .hours .btn { min-height: 40px; }
  .al-toast {
    position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); z-index: 9; max-width: calc(100vw - 32px);
    background: var(--primary-text-color); color: var(--primary-background-color); padding: 10px 16px;
    border-radius: 12px; font-size: 14px; box-shadow: 0 6px 24px rgba(0, 0, 0, .3);
  }
`;

const initial = (name) => (name || "?").trim().charAt(0).toUpperCase();
const pic = (p) => (p.picture ? `<img alt="" src="${esc(p.picture)}">` : esc(initial(p.name)));
const dotsOf = (sure) => (SURE.find(([k]) => k === sure) || SURE[1])[1];

export class AlertsView {
  constructor(panel, box) {
    this.panel = panel;
    this.box = box;
    this.data = null;
    this.editing = null; // the alert being made or changed
    let kept = {};
    try {
      kept = JSON.parse(localStorage.getItem(VIEW_KEY) || "{}");
    } catch (err) {
      kept = {};
    }
    this.person = kept.person || null;
    this.view = kept.view === "settings" ? "settings" : "alerts";
    this._outside = (ev) => {
      if (this.menuOpen && !ev.composedPath().some((n) => n?.classList?.contains?.("al-top"))) this._menu(false);
    };
    document.addEventListener("click", this._outside);
  }

  close() {
    document.removeEventListener("click", this._outside);
    clearTimeout(this._toastTimer);
    clearTimeout(this._syncTimer);
    clearInterval(this._poll);
    this._unsub?.();
    this._closed = true;
  }

  // Stay in step with every other page that changes alerts: Home Assistant says when
  // something changed; a page without that connection asks every few seconds.
  watch() {
    if (this._watching) return;
    this._watching = true;
    const soon = () => {
      clearTimeout(this._syncTimer);
      this._syncTimer = setTimeout(() => this.sync(), 1200); // a save may reload the integration
    };
    const connection = this.hass?.connection;
    if (connection?.subscribeEvents) {
      connection.subscribeEvents(soon, `${DOMAIN}_alerts_changed`).then((off) => {
        if (this._closed) off();
        else this._unsub = off;
      }).catch(() => {});
    } else {
      this._poll = setInterval(() => {
        if (!document.hidden) this.sync();
      }, 5000);
    }
  }

  async sync() {
    if (this._closed || this._syncing) return;
    this._syncing = true;
    let fresh = null;
    try {
      fresh = await this.hass.callWS({ type: `${DOMAIN}/alerts` });
    } catch (err) {
      fresh = null;
    }
    this._syncing = false;
    if (this._closed) return;
    const again = (ms) => {
      clearTimeout(this._syncTimer);
      this._syncTimer = setTimeout(() => this.sync(), ms);
    };
    if (!fresh?.loaded) return this._poll ? undefined : again(2000); // reloading: back in a moment
    if (JSON.stringify(fresh) === JSON.stringify(this.data)) return;
    // Never under someone's hands: an open alert or a field being typed in waits.
    const at = this.box.getRootNode().activeElement;
    const typing = at && this.box.contains(at) && at.matches("input:not([type=checkbox]):not([type=radio]), select, textarea");
    if (this.editing || typing || this.menuOpen) return again(3000);
    this.data = fresh;
    this.draw();
  }

  get hass() {
    return this.panel._hass;
  }

  get dirty() {
    return Boolean(this.editing && JSON.stringify(this.editing.alert) !== this.editing.start);
  }

  async load(afterReload = false) {
    // After a save that reloads the integration: wait for the new run to be back.
    if (afterReload) await this.panel._loadRoster(true);
    try {
      this.data = await this.hass.callWS({ type: `${DOMAIN}/alerts` });
    } catch (err) {
      this.data = { loaded: false };
    }
    this.draw();
    this.watch();
  }

  get who() {
    const people = this.data?.people || [];
    return people.find((p) => p.id === this.person) || people[0] || null;
  }

  _keep() {
    try {
      localStorage.setItem(VIEW_KEY, JSON.stringify({ person: this.person, view: this.view }));
    } catch (err) {
      // private browsing: the choice just isn't remembered
    }
  }

  toast(text) {
    this.box.querySelector(".al-toast")?.remove();
    const el = document.createElement("div");
    el.className = "al-toast";
    el.setAttribute("role", "alert");
    el.textContent = text;
    this.box.append(el);
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.remove(), 6000);
  }

  // The person's own colour: the base colour Material You Utilities keeps for their Home
  // Assistant user, then its colour for everyone; without it, the theme's colour.
  _color(person) {
    if (person?.color) return person.color;
    const states = this.hass.states || {};
    const user = person?.person && states[person.person]?.attributes?.user_id;
    const base = "input_text.material_you_base_color";
    const color = (user && states[`${base}_${user}`]?.state) || states[base]?.state;
    return typeof color === "string" && /^#[0-9a-f]{6}$/i.test(color.trim()) ? color.trim() : "";
  }

  draw() {
    const d = this.data;
    if (!d) {
      this.box.innerHTML = `<div class="card muted">Loading…</div>`;
      return;
    }
    if (!d.loaded) {
      this.box.innerHTML = `<div class="card muted">Neighborhood Watch isn't running.</div>`;
      return;
    }
    // While an alert is open, the forms below the tab step aside.
    for (let el = this.box.nextElementSibling; el; el = el.nextElementSibling) el.hidden = Boolean(this.editing);
    if (this.editing) return this._drawEdit();
    const who = this.who;
    if (!who) {
      this.box.innerHTML = `<style>${STYLE}</style><div class="al-top"></div>
        <div class="card"><h3>Nobody gets alerts yet</h3>
        <div class="hint">Pick who should get them. They need the Home Assistant app on their phone.</div>
        <div class="picks" style="margin-top: 12px"></div></div>`;
      const picks = this.box.querySelector(".picks");
      for (const o of d.others) {
        const b = document.createElement("button");
        b.className = "pick";
        b.textContent = o.name;
        b.addEventListener("click", () => this._addPerson(o));
        picks.append(b);
      }
      const other = document.createElement("button");
      other.className = "pick";
      other.textContent = "Someone else…";
      other.addEventListener("click", () => this.panel._edit("people", null));
      picks.append(other);
      return;
    }
    this.person = who.id;
    const color = this._color(who);
    this.box.innerHTML = `<style>${STYLE}</style>
      <div class="al-top"${color ? ` style="--nw-who: ${esc(color)}"` : ""}>
        <button class="who" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(who.name)}. Change person">${pic(who)}</button>
        <div class="al-tabs" role="tablist" aria-label="${esc(who.name)}">
          <button role="tab" data-view="settings" aria-selected="${this.view === "settings"}">Settings</button>
          <button role="tab" data-view="alerts" aria-selected="${this.view === "alerts"}">Alerts</button>
        </div>
        <div class="who-menu" role="menu" hidden></div>
      </div>
      <div class="al-body"></div>`;
    this.box.querySelector(".who").addEventListener("click", () => this._menu(!this.menuOpen));
    for (const b of this.box.querySelectorAll(".al-tabs button")) {
      b.addEventListener("click", () => {
        this.view = b.dataset.view;
        this._keep();
        this.draw();
      });
    }
    this.menuOpen = false;
    const body = this.box.querySelector(".al-body");
    if (this.view === "settings") this._drawSettings(body, who);
    else this._drawList(body, who);
  }

  // ---- the person circle's list ----

  _menu(open, copying = false) {
    const menu = this.box.querySelector(".who-menu");
    const button = this.box.querySelector(".who");
    if (!menu || !button) return;
    this.menuOpen = open;
    button.setAttribute("aria-expanded", String(open));
    menu.hidden = !open;
    if (!open) return;
    const d = this.data;
    const who = this.who;
    const others = d.people.filter((p) => p.id !== who.id);
    if (copying) {
      menu.innerHTML = `<div class="sub" style="padding: 8px 10px">Copy ${esc(who.name)}'s setup to</div>${others
        .map((p) => `<button role="menuitem" data-copy="${esc(p.id)}"><span class="pic">${pic(p)}</span><span class="name">${esc(p.name)}</span></button>`)
        .join("")}`;
    } else {
      menu.innerHTML = `${d.people
        .map((p) => `<button role="menuitemradio" aria-checked="${p.id === who.id}" data-person="${esc(p.id)}"><span class="pic"${this._color(p) ? ` style="box-shadow: 0 0 0 2px ${esc(this._color(p))}"` : ""}>${pic(p)}</span><span class="name">${esc(p.name)}</span></button>`)
        .join("")}${d.others
        .map((o, i) => `<button role="menuitem" data-other="${i}"><span class="pic">${pic(o)}</span><span class="name">${esc(o.name)}</span><span class="sub">Not set up</span></button>`)
        .join("")}<hr>${others.length ? `<button role="menuitem" data-copying><span class="name">Copy ${esc(who.name)}'s setup to…</span></button>` : ""}
        <button role="menuitem" data-new><span class="name">Add someone else…</span></button>`;
    }
    for (const b of menu.querySelectorAll("button")) {
      b.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (b.dataset.person) {
          this.person = b.dataset.person;
          this._keep();
          this.draw();
        } else if (b.dataset.other !== undefined) {
          this._menu(false);
          this._addPerson(d.others[Number(b.dataset.other)]);
        } else if (b.dataset.copy) {
          this._menu(false);
          this._copy(who, d.people.find((p) => p.id === b.dataset.copy));
        } else if (b.dataset.new !== undefined) {
          this._menu(false);
          this.panel._edit("people", null);
        } else {
          this._menu(true, true);
        }
      });
    }
    menu.querySelector("button")?.focus();
    menu.onkeydown = (ev) => {
      if (ev.key === "Escape") {
        this._menu(false);
        button.focus();
      }
    };
  }

  async _addPerson(other) {
    if (!confirm(`Send Neighborhood Watch alerts to ${other.name}'s phone?`)) return;
    try {
      const made = await this.hass.callWS({ type: `${DOMAIN}/person/add`, person: other.person });
      this.person = made.id;
      this._keep();
      await this.load(true);
    } catch (err) {
      this.toast(errText(err));
    }
  }

  async _copy(from, to) {
    if (!to) return;
    const question = `Copy ${from.name}'s setup to ${to.name}? ${to.name}'s alerts, quiet places and hours, sound and mutes are replaced.`;
    if (!confirm(question)) return;
    try {
      await this.hass.callWS({ type: `${DOMAIN}/person/copy`, source: from.id, target: to.id });
      await this.load();
      this.toast(`Copied to ${to.name}.`);
    } catch (err) {
      this.toast(errText(err));
    }
  }

  // ---- Alerts: the list ----

  _where(alert) {
    if ((alert.where || []).includes(EVERY)) return "All cameras";
    const names = Object.fromEntries(this.data.cameras.map((c) => [c.slug, c.name]));
    return alert.where.map((s) => names[s] || s).join(", ");
  }

  _drawList(body, who) {
    const mine = this.data.alerts.filter((a) => !a.only?.length || a.only.includes(who.id));
    const hidden = this.data.alerts.length - mine.length;
    const on = mine.filter((a) => !a.off.includes(who.id));
    const ringing = who.ring ? on.filter((a) => a.ring).length : 0;
    const summary = `${on.length} of ${mine.length} ${mine.length === 1 ? "alert is" : "alerts are"} on for ${who.name}. ${
      ringing ? `${ringing} ${ringing === 1 ? "is" : "are"} critical.` : who.ring ? "None are critical." : "None are critical: critical alerts are off in Settings."
    }`;
    body.innerHTML = `<p class="intro" style="margin-top: 0">${esc(summary)}</p>
      <div class="card flush"><ul class="list"></ul></div>
      ${hidden ? `<p class="hint" style="margin: -8px 4px 16px">${hidden} more ${hidden === 1 ? "alert is" : "alerts are"} only for other people.</p>` : ""}
      <div class="al-foot"><button class="btn" id="al-new"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${PLUS}"/></svg>Create alert</button></div>`;
    const list = body.querySelector(".list");
    const missing = document.createElement("li");
    missing.className = "al-row plain";
    missing.innerHTML = `<span class="text"><div class="name">Missing mode</div>
      <div class="sub">Any camera · <span class="rings">always critical</span> · while an animal is marked missing</div></span>
      <label class="switch"><input type="checkbox" aria-label="${esc(who.name)} gets missing mode alerts" ${who.missing_alerts ? "checked" : ""}><span></span></label>`;
    missing.querySelector("input").addEventListener("change", (ev) => this._savePerson(who, { missing_alerts: ev.target.checked }));
    list.append(missing);
    for (const alert of mine) {
      const li = document.createElement("li");
      li.className = "al-row";
      const sure = alert.what.every((t) => t === "motion") ? "" : ` · <span class="dots" aria-label="${esc((SURE.find(([k]) => k === alert.sure) || SURE[1])[2])}">${dotsOf(alert.sure)}</span>`;
      const forWhom = alert.only?.length ? this.data.people.filter((p) => alert.only.includes(p.id)).map((p) => p.name).join(", ") : "everyone";
      const except = alert.except?.length ? ` · except ${esc(alert.except.map((n) => n.replace(/\b\w/g, (c) => c.toUpperCase())).join(", "))}` : "";
      li.innerHTML = `<button class="item" aria-label="Change the ${esc(alert.label)} alert">
          <span class="text"><div class="name">${esc(alert.label)}</div>
          <div class="sub">${esc(this._where(alert))}${sure} · ${alert.ring ? `<span class="rings">critical</span>` : "normal"} · ${alert.every ? "every time" : "once per visit"} · ${esc(whenText(alert) || "any time")} · ${esc(forWhom)}${except}</div></span></button>
        <label class="switch"><input type="checkbox" aria-label="${esc(who.name)} gets the ${esc(alert.label)} alert" ${alert.off.includes(who.id) ? "" : "checked"}><span></span></label>`;
      li.querySelector(".item").addEventListener("click", () => this._edit(alert));
      li.querySelector("input").addEventListener("change", async (ev) => {
        const input = ev.target;
        try {
          await this.hass.callWS({ type: `${DOMAIN}/alerts/toggle`, alert_id: alert.id, person: who.id, on: input.checked });
          alert.off = input.checked ? alert.off.filter((p) => p !== who.id) : [...alert.off, who.id];
          this.draw();
        } catch (err) {
          input.checked = !input.checked;
          this.toast(errText(err));
        }
      });
      list.append(li);
    }
    body.querySelector("#al-new").addEventListener("click", () => this._edit(null));
  }

  // ---- Create alert / change one ----

  _edit(alert) {
    const fresh = { what: [], where: [EVERY], ring: false, sure: "medium", every: false, except: [], only: [], start: null, end: null, days: [] };
    const copy = alert
      ? { id: alert.id, what: [...alert.what], where: [...alert.where], ring: alert.ring, sure: alert.sure, every: alert.every, except: [...(alert.except || [])], only: [...(alert.only || [])], start: alert.start || null, end: alert.end || null, days: [...(alert.days || [])] }
      : fresh;
    this.editing = { alert: copy, isNew: !alert, label: alert?.label, start: JSON.stringify(copy) };
    this.draw();
  }

  _drawEdit() {
    const d = this.data;
    const a = this.editing.alert;
    const e = this.editing;
    const groups = ["group", "animal", "wildlife", "other"];
    const anything = a.what.includes(EVERY);
    // The wildlife list is long: the pests and what's picked show, the rest behind one button.
    const short = (w) => e.allWild || w.group !== "wildlife" || w.pest || a.what.includes(w.token);
    const whatHtml = groups
      .map((g) => {
        // With "Anything at all" picked the single names are listed once, under Except.
        const items = d.what.filter((w) => w.group === g && (!anything || g === "group"));
        if (!items.length) return "";
        const more = items.some((w) => !short(w)) ? `<button class="pick" id="al-wild">More wildlife…</button>` : "";
        return `<div class="sub muted" style="font-size: 13px; margin: 10px 0 6px">${GROUP_TITLES[g]}</div><div class="picks">${items
          .filter(short)
          .map((w) => `<button class="pick" data-what="${esc(w.token)}" aria-pressed="${a.what.includes(w.token)}">${esc(w.label)}${w.pest ? " (pest)" : ""}</button>`)
          .join("")}${more}</div>`;
      })
      .join("");
    const all = a.where.includes(EVERY);
    const exceptNames = d.what.filter((w) => w.group !== "group");
    const onlyMotion = a.what.length > 0 && a.what.every((t) => t === "motion");
    e.timed ??= Boolean(a.start || a.end || a.days.length);
    const everyone = !a.only.length;
    const labels = Object.fromEntries(d.what.map((w) => [w.token, w.label]));
    // The whole alert in one line, kept up to date as you pick.
    const line = [
      a.what.length ? a.what.map((t) => labels[t] || t).join(", ") : "Nothing picked yet",
      a.where.length ? this._where(a) : "no camera",
      whenText(a) || "any time",
      everyone ? "everyone" : d.people.filter((p) => a.only.includes(p.id)).map((p) => p.name).join(", "),
      a.ring ? "critical" : "normal",
    ].join(" · ");
    this.box.innerHTML = `<style>${STYLE}</style>
      <div class="back"><button id="al-back"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${BACK}"/></svg>Alerts</button></div>
      <h2 tabindex="-1" style="margin: 0 4px 6px">${e.isNew ? "Create alert" : esc(e.label)}</h2>
      <p class="intro" style="margin: 0 4px 12px" aria-live="polite">${esc(line)}</p>
      <div class="card al-edit">
        <h4>Alert about</h4>${whatHtml}
        ${anything ? `<div class="sub muted" style="font-size: 13px; margin: 10px 0 6px">Except (optional)</div><div class="picks">${exceptNames
          .map((w) => `<button class="pick" data-except="${esc(w.label.toLowerCase())}" aria-pressed="${a.except.includes(w.label.toLowerCase())}">${esc(w.label)}</button>`)
          .join("")}</div>` : ""}
        <h4>On which cameras</h4>
        <div class="picks"><button class="pick" data-where="${EVERY}" aria-pressed="${all}">All cameras</button>${d.cameras
          .map((c) => `<button class="pick" data-where="${esc(c.slug)}" aria-pressed="${!all && a.where.includes(c.slug)}">${esc(c.name)}</button>`)
          .join("")}</div>
        <h4>Who gets it</h4>
        <div class="picks">${d.people
          .map((p) => `<button class="pick" data-only="${esc(p.id)}" aria-pressed="${everyone || a.only.includes(p.id)}">${esc(p.name)}</button>`)
          .join("")}</div>
        <h4>When</h4>
        <div class="seg" role="radiogroup" aria-label="When">
          <label><input type="radio" name="al-timed" value="" ${e.timed ? "" : "checked"}>Any time</label>
          <label><input type="radio" name="al-timed" value="1" ${e.timed ? "checked" : ""}>Set times</label></div>
        ${e.timed ? `<div class="group" style="margin-top: 10px"><input type="time" id="al-from" aria-label="From" value="${esc((a.start || "").slice(0, 5))}">
          <span>to</span><input type="time" id="al-to" aria-label="Until" value="${esc((a.end || "").slice(0, 5))}"></div>
        ${dayPicks(a.days, "data-day")}
        <div class="hint">No times: all day, on the days picked.</div>` : ""}
        <h4>How loud</h4>
        <div class="seg" role="radiogroup" aria-label="How loud">
          <label><input type="radio" name="al-ring" value="" ${a.ring ? "" : "checked"}>Normal</label>
          <label><input type="radio" name="al-ring" value="1" ${a.ring ? "checked" : ""}>Critical</label></div>
        <div class="hint">Critical sounds even when the phone is silent.</div>
        <details class="al-more" ${e.more ? "open" : ""}><summary>More options</summary>
          ${onlyMotion ? "" : `<div class="row" style="margin-top: 12px"><span class="label" id="al-sure-l">How sure it must be</span>
            <div class="seg" role="radiogroup" aria-labelledby="al-sure-l">${SURE.map(
              ([k, dots, text]) => `<label><input type="radio" name="al-sure" value="${k}" ${a.sure === k ? "checked" : ""}><span class="dots" aria-hidden="true">${dots}</span>${text}</label>`
            ).join("")}</div></div>`}
          <div class="row"><span class="label" id="al-rep-l">Repeat</span>
            <div class="seg" role="radiogroup" aria-labelledby="al-rep-l">
              <label><input type="radio" name="al-every" value="" ${a.every ? "" : "checked"}>Once per visit</label>
              <label><input type="radio" name="al-every" value="1" ${a.every ? "checked" : ""}>Every sighting</label></div></div>
        </details>
      </div>
      <div class="al-foot">
        ${e.isNew ? "" : `<button class="btn danger left" id="al-delete">Delete</button>
        ${this.who ? `<button class="btn quiet" id="al-test">Send test to ${esc(this.who.name)}</button>` : ""}`}
        <button class="btn quiet" id="al-cancel">Cancel</button>
        <button class="btn" id="al-save"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${CHECK}"/></svg>Save</button>
      </div>`;
    const toggle = (list, value) => (list.includes(value) ? list.filter((v) => v !== value) : [...list, value]);
    const redraw = (focus) => {
      this._drawEdit();
      if (focus) this.box.querySelector(focus)?.focus();
    };
    for (const b of this.box.querySelectorAll("[data-what]")) {
      b.addEventListener("click", () => {
        const t = b.dataset.what;
        a.what = t === EVERY ? (anything ? [] : [EVERY]) : toggle(a.what.filter((x) => x !== EVERY), t);
        if (!a.what.includes(EVERY)) a.except = [];
        redraw(`[data-what="${CSS.escape(t)}"]`);
      });
    }
    for (const b of this.box.querySelectorAll("[data-except]")) {
      b.addEventListener("click", () => {
        a.except = toggle(a.except, b.dataset.except);
        redraw(`[data-except="${CSS.escape(b.dataset.except)}"]`);
      });
    }
    for (const b of this.box.querySelectorAll("[data-where]")) {
      b.addEventListener("click", () => {
        const s = b.dataset.where;
        a.where = s === EVERY ? (all ? [] : [EVERY]) : toggle(a.where.filter((x) => x !== EVERY), s);
        redraw(`[data-where="${CSS.escape(s)}"]`);
      });
    }
    for (const b of this.box.querySelectorAll("[data-only]")) {
      b.addEventListener("click", () => {
        // Nobody stored means everyone, and everyone picked is stored as nobody again.
        const next = toggle(everyone ? d.people.map((p) => p.id) : a.only, b.dataset.only);
        if (!next.length) return this.toast("Someone has to get it. To stop it for everyone, delete the alert.");
        a.only = next.length === d.people.length ? [] : next;
        redraw(`[data-only="${CSS.escape(b.dataset.only)}"]`);
      });
    }
    for (const r of this.box.querySelectorAll("[name=al-ring]")) {
      r.addEventListener("change", () => {
        a.ring = Boolean(r.value);
        redraw(`[name=al-ring][value="${r.value}"]`);
      });
    }
    for (const r of this.box.querySelectorAll("[name=al-timed]")) {
      r.addEventListener("change", () => {
        e.timed = Boolean(r.value);
        if (!e.timed) [a.start, a.end, a.days] = [null, null, []];
        redraw(`[name=al-timed][value="${r.value}"]`);
      });
    }
    this.box.querySelector("#al-wild")?.addEventListener("click", () => {
      e.allWild = true;
      redraw("[data-what]");
    });
    const more = this.box.querySelector(".al-more");
    more.addEventListener("toggle", () => (e.more = more.open));
    for (const r of this.box.querySelectorAll("[name=al-sure]")) r.addEventListener("change", () => (a.sure = r.value));
    for (const r of this.box.querySelectorAll("[name=al-every]")) r.addEventListener("change", () => (a.every = Boolean(r.value)));
    const time = (id) => {
      const v = this.box.querySelector(id).value;
      return v ? `${v}:00` : null;
    };
    for (const id of e.timed ? ["#al-from", "#al-to"] : []) {
      this.box.querySelector(id).addEventListener("change", () => {
        [a.start, a.end] = [time("#al-from"), time("#al-to")];
        redraw(id); // the line at the top
      });
    }
    for (const b of this.box.querySelectorAll("[data-day]")) {
      b.addEventListener("click", () => {
        const next = toggleDay(a.days, Number(b.dataset.day));
        if (next === null) return this.toast("Keep at least one day on, or delete the alert.");
        a.days = next;
        redraw(`[data-day="${b.dataset.day}"]`);
      });
    }
    this.box.querySelector("#al-test")?.addEventListener("click", async (ev) => {
      if (this.dirty) return this.toast("Save your changes first: the test sends the saved alert.");
      const who = this.who;
      ev.target.disabled = true;
      try {
        const r = await this.hass.callWS({ type: `${DOMAIN}/alerts/test`, alert_id: a.id, person: who.id });
        const text = !r.sent
          ? `Not sent: ${who.name} is in a quiet place or quiet hours set to no alerts at all.`
          : r.rings
            ? `Sent to ${who.name}'s phone as a critical alert.`
            : r.why === "quiet"
              ? `Sent to ${who.name}'s phone as a normal alert: they are in a quiet place or quiet hours.`
              : r.why === "person"
                ? `Sent to ${who.name}'s phone as a normal alert: critical alerts are off in their Settings.`
                : `Sent to ${who.name}'s phone as a normal alert.`;
        this.toast(text);
      } catch (err) {
        this.toast(errText(err));
      }
      ev.target.disabled = false;
    });
    const leave = () => {
      this.editing = null;
      this.draw();
    };
    const cancel = () => {
      if (!this.dirty || confirm("Leave without saving? Your changes here will be lost.")) leave();
    };
    this.box.querySelector("#al-back").addEventListener("click", cancel);
    this.box.querySelector("#al-cancel").addEventListener("click", cancel);
    this.box.querySelector("#al-delete")?.addEventListener("click", async (ev) => {
      if (!confirm(`Delete the ${this.editing.label} alert? Nobody gets it any more.`)) return;
      ev.target.disabled = true;
      try {
        await this.hass.callWS({ type: `${DOMAIN}/alerts/delete`, alert_id: a.id });
        this.editing = null;
        await this.load(true);
      } catch (err) {
        ev.target.disabled = false;
        this.toast(errText(err));
      }
    });
    const save = this.box.querySelector("#al-save");
    save.addEventListener("click", async () => {
      if (!a.what.length) return this.toast("Pick what the alert is for.");
      if (!a.where.length) return this.toast("Pick at least one camera.");
      if (Boolean(a.start) !== Boolean(a.end)) return this.toast("Set both times, or leave both empty for all day.");
      if (a.start && a.start === a.end) return this.toast("The two times need to differ.");
      save.disabled = true;
      try {
        await this.hass.callWS({ type: `${DOMAIN}/alerts/save`, alert: a });
        this.editing = null;
        await this.load(true);
      } catch (err) {
        save.disabled = false;
        this.toast(errText(err));
      }
    });
  }

  // ---- Settings: one person's own ----

  async _savePerson(who, changes, ring) {
    try {
      const msg = { type: `${DOMAIN}/person/save`, person_id: who.id, changes };
      if (ring !== undefined) msg.ring = ring;
      await this.hass.callWS(msg);
      Object.assign(who, changes);
      if (ring !== undefined) who.ring = ring;
      if ("notify_service" in changes) return this.load(true); // their switch moves to the new phone
      if ("quiet_times" in changes) return this.load(); // as stored: in time order, each once
      this.draw();
    } catch (err) {
      this.toast(errText(err));
      this.draw(); // back to what is saved
    }
  }

  _drawSettings(body, who) {
    const d = this.data;
    const subjects = d.what.filter((w) => w.group !== "group");
    const hoursRows = [...(who.quiet_times || []), ...(this._newHours?.person === who.id ? this._newHours.rows : [])];
    const phones = d.phones.some((p) => p.service === who.notify_service) ? d.phones : [{ service: who.notify_service, name: who.notify_service }, ...d.phones];
    body.innerHTML = `<div class="card al-set">
        <div class="field"><label class="label" for="al-phone">Alerts go to</label>
          <select id="al-phone">${phones.map((p) => `<option value="${esc(p.service)}" ${p.service === who.notify_service ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select></div>
        <div class="toggle"><span class="text"><div>Gets critical alerts</div>
          <div class="hint">Off: every alert arrives as a normal one.</div></span>
          <label class="switch"><input type="checkbox" id="al-ringer" aria-label="Gets critical alerts" ${who.ring ? "checked" : ""}><span></span></label></div>
        <div class="toggle"><span class="text"><div>Gets missing mode alerts</div>
          <div class="hint">While an animal is marked missing, every possible sighting is a critical alert for ${esc(who.name)}.</div></span>
          <label class="switch"><input type="checkbox" id="al-missing" aria-label="Gets missing mode alerts" ${who.missing_alerts ? "checked" : ""}><span></span></label></div>
        <details class="al-more" ${this._setMore ? "open" : ""}><summary>More options</summary>
        <div class="field"><span class="label">Critical sound and volume</span>
          <div class="group"><input type="text" id="al-sound" aria-label="Critical sound (iPhone)" value="${esc(who.critical_sound)}" size="14">
          <input type="range" id="al-volume" aria-label="Critical volume" min="0.1" max="1" step="0.1" value="${Number(who.critical_volume) || 0.7}">
          <span id="al-volume-out" class="muted">${Math.round((Number(who.critical_volume) || 0.7) * 100)}%</span></div>
          <div class="hint">The sound is a file name from the iPhone app, or default; Android ignores it. Missing mode is always at full volume.</div></div>
        <div class="field"><span class="label">Never alert ${esc(who.name)} about</span>
          <div class="picks">${subjects.map((w) => `<button class="pick" data-mute="${esc(w.label.toLowerCase())}" aria-pressed="${who.muted.includes(w.label.toLowerCase())}">${esc(w.label)}</button>`).join("")}</div>
          <div class="hint">Whatever the alerts say. Missing mode alerts still arrive.</div></div>
        </details>
      </div>
      <h3 style="margin: 0 4px 12px">Quiet</h3>
      <div class="card al-set">
        <div class="field"><span class="label">Quiet places</span>
          ${who.person
            ? `<div class="picks">${d.zones.map((z) => `<button class="pick" data-zone="${esc(z.zone)}" aria-pressed="${who.quiet_zones.includes(z.zone)}">${esc(z.name)}</button>`).join("")}</div>`
            : `<div class="hint" style="margin: 0">Needs a Home Assistant person for ${esc(who.name)}: set it under More below.</div>`}</div>
        <div class="field"><span class="label">Quiet hours</span>
          <div class="hours">${hoursRows
            .map(([start, end, days], i) => `<div data-hours="${i}" data-days="${esc(JSON.stringify(days || []))}"><div class="group">
              <input type="time" data-part="0" aria-label="Quiet hours ${i + 1} start" value="${esc((start || "").slice(0, 5))}">
              <span>to</span><input type="time" data-part="1" aria-label="Quiet hours ${i + 1} end" value="${esc((end || "").slice(0, 5))}">
              <button class="btn quiet" data-drop="${i}" aria-label="Remove quiet hours ${i + 1}">Remove</button></div>
              ${dayPicks(days, `data-hours-day="${i}" data-d`)}</div>`)
            .join("")}</div>
          <button class="btn quiet" id="al-add-hours" style="margin-top: 10px">Add quiet hours</button></div>
        <div class="field"><span class="label" id="al-mode-l">In a quiet place or during quiet hours</span>
          <div class="seg" role="radiogroup" aria-labelledby="al-mode-l">
            <label><input type="radio" name="al-mode" value="normal" ${who.quiet_mode === "none" ? "" : "checked"}>No critical alerts</label>
            <label><input type="radio" name="al-mode" value="none" ${who.quiet_mode === "none" ? "checked" : ""}>No alerts at all</label></div>
          <div class="hint">No critical alerts: they arrive as normal ones. Missing mode alerts always arrive, as normal ones.</div></div>
      </div>
      <div class="al-foot"><button class="btn quiet" id="al-more">Name, person or remove</button></div>`;
    const $ = (id) => body.querySelector(`#${id}`);
    body.querySelector(".al-more").addEventListener("toggle", (ev) => (this._setMore = ev.target.open));
    $("al-phone").addEventListener("change", (ev) => this._savePerson(who, { notify_service: ev.target.value }));
    $("al-ringer").addEventListener("change", (ev) => this._savePerson(who, {}, ev.target.checked));
    $("al-missing").addEventListener("change", (ev) => this._savePerson(who, { missing_alerts: ev.target.checked }));
    $("al-sound").addEventListener("change", (ev) => this._savePerson(who, { critical_sound: ev.target.value.trim() || "default" }));
    $("al-volume").addEventListener("input", (ev) => ($("al-volume-out").textContent = `${Math.round(Number(ev.target.value) * 100)}%`));
    $("al-volume").addEventListener("change", (ev) => this._savePerson(who, { critical_volume: Number(ev.target.value) }));
    const toggle = (list, value) => (list.includes(value) ? list.filter((v) => v !== value) : [...list, value]);
    for (const b of body.querySelectorAll("[data-mute]")) b.addEventListener("click", () => this._savePerson(who, { muted: toggle(who.muted, b.dataset.mute) }));
    for (const b of body.querySelectorAll("[data-zone]")) b.addEventListener("click", () => this._savePerson(who, { quiet_zones: toggle(who.quiet_zones, b.dataset.zone) }));
    // Windows with both times in are saved; one still being typed waits on the page.
    const saveHours = (rows) => {
      const full = rows.filter(([s, e]) => s && e);
      if (full.some(([s, e]) => s === e)) return this.toast("Quiet hours need different start and end times.");
      this._newHours = rows.filter(([s, e]) => !(s && e)).length ? { person: who.id, rows: rows.filter(([s, e]) => !(s && e)) } : null;
      const sec = (t) => (t.length === 5 ? `${t}:00` : t);
      this._savePerson(who, { quiet_times: full.map(([s, e, days]) => (days?.length ? [sec(s), sec(e), days] : [sec(s), sec(e)])) });
    };
    const readHours = () =>
      [...body.querySelectorAll("[data-hours]")].map((row) => [...[...row.querySelectorAll("input")].map((i) => i.value), JSON.parse(row.dataset.days || "[]")]);
    for (const b of body.querySelectorAll("[data-hours-day]")) {
      b.addEventListener("click", () => {
        const rows = readHours();
        const i = Number(b.dataset.hoursDay);
        const next = toggleDay(rows[i][2], Number(b.dataset.d));
        if (next === null) return this.toast("Keep at least one day on, or remove these quiet hours.");
        rows[i][2] = next;
        if (rows[i][0] && rows[i][1]) return saveHours(rows);
        // Not saved yet (no times): the days wait on the page with it.
        this._newHours = { person: who.id, rows: rows.filter(([s, e]) => !(s && e)) };
        this.draw();
      });
    }
    for (const input of body.querySelectorAll("[data-hours] input")) {
      input.addEventListener("change", () => {
        const rows = readHours();
        const mine = rows[Number(input.closest("[data-hours]").dataset.hours)];
        if (mine[0] && mine[1]) saveHours(rows); // saved once both are in
      });
    }
    for (const b of body.querySelectorAll("[data-drop]")) {
      b.addEventListener("click", () => saveHours(readHours().filter((_r, i) => i !== Number(b.dataset.drop))));
    }
    $("al-add-hours").addEventListener("click", () => {
      const waiting = this._newHours?.person === who.id ? this._newHours.rows : [];
      this._newHours = { person: who.id, rows: [...waiting, ["", "", []]] };
      this.draw();
      const rows = this.box.querySelectorAll("[data-hours]");
      rows[rows.length - 1]?.querySelector("input")?.focus();
    });
    for (const r of body.querySelectorAll("[name=al-mode]")) r.addEventListener("change", () => this._savePerson(who, { quiet_mode: r.value }));
    $("al-more").addEventListener("click", () => this.panel._edit("people", { id: who.id, name: who.name }));
  }
}
