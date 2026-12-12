/*
 * Neighborhood Watch card — ships with the integration and finds its own devices:
 * animals (photo, where and when, on camera now, missing mode), wildlife, the night
 * summary, each camera's last detection with Right / Wrong buttons, and the switches.
 * Every section can be turned off, devices hidden, and the layout tuned in the editor.
 */
// Fetched with this file's version, so an update always brings all of the card's files.
const VERSION = new URL(import.meta.url).search;
const { NWSprites } = await import(new URL("./neighborhood-watch-sprites.js" + VERSION, import.meta.url).href);
const { DOMAIN, esc, ago, FOLD_KEY, ACT_PAGE, TYPE_IT, TYPED_RESERVED, picked } = await import(new URL("./neighborhood-watch-card-shared.js" + VERSION, import.meta.url).href);
const { STYLE } = await import(new URL("./neighborhood-watch-card-style.js" + VERSION, import.meta.url).href);
const { photoMethods } = await import(new URL("./neighborhood-watch-card-photo.js" + VERSION, import.meta.url).href);
const { reviewMethods } = await import(new URL("./neighborhood-watch-card-review.js" + VERSION, import.meta.url).href);
const { sectionMethods } = await import(new URL("./neighborhood-watch-card-sections.js" + VERSION, import.meta.url).href);
const SECTIONS = [
  { value: "review", label: "To review" },
  { value: "animals", label: "Animals" },
  { value: "wildlife", label: "Wildlife" },
  { value: "summary", label: "Last night" },
  { value: "recent", label: "Recent detections" },
  { value: "activity", label: "Activity" },
  { value: "switches", label: "Alerts that ring" },
  { value: "scan", label: "Scan a folder" },
];
// The entities whose state the card shows; anything else changing needs no redraw.
const SHOWN = new Set([
  "night_summary", "to_review", "wildlife", "last_scan", "alert",
  "last_seen", "last_photo", "location", "on_camera", "sightings_tonight", "recently_absent", "missing_mode",
  "last_detection", "last_frame",
]);

class NeighborhoodWatchCard extends HTMLElement {
  setConfig(config) {
    this._config = {
      title: "Neighborhood Watch",
      // Scanning needs the local detector, so that section is opt-in.
      sections: SECTIONS.map((s) => s.value).filter((v) => v !== "scan"),
      hide: [],
      columns: 3,
      photo_height: 140,
      photo_hours: 12,
      review_limit: 6,
      order: "recent",
      ...config,
    };
    this._sectionsSet = !!config && "sections" in config;
    this._sig = null;
    this._signed = this._signed || {};
    this._broken = this._broken || new Map();  // path -> when it was given up on
    this._answered = this._answered || new Set(); // answered here: their buttons stay off
    this._hidden = this._hidden || new Map(); // answered in To review: id -> how it was listed then
    this._leaving = this._leaving || new Map(); // the same, while its card is animating away
    this._boxed = this._boxed || new Set(); // a box was drawn here
    if (this._hass) this._render();
  }

  connectedCallback() {
    // A quiet system sends no updates, so refresh each minute to keep "x min ago" true.
    if (!this._tick) this._tick = setInterval(() => this._onTick(), 60000);
    if (!this._onKey) {
      this._onKey = (ev) => {
        if (ev.key === "Escape" && this._zoom) this._closeLightbox();
      };
      window.addEventListener("keydown", this._onKey);
    }
    if (!this._onRelease) {
      // The press may end outside the card; the click (if any) fires before this timeout.
      this._onRelease = () => {
        if (!this._pressing) return;
        this._pressing = false;
        setTimeout(() => this._resume());
      };
      window.addEventListener("pointerup", this._onRelease);
      window.addEventListener("pointercancel", this._onRelease);
    }
    // Put back on the page (edit mode, a view laid out again): the sprites were stopped.
    if (this.shadowRoot && this._hass && this._config) {
      this._parts = null;
      this._render(true);
    }
  }

  disconnectedCallback() {
    this._stopSprites?.();
    this._stopSprites = null;
    clearInterval(this._tick);
    this._tick = null;
    window.removeEventListener("keydown", this._onKey);
    this._onKey = null;
    window.removeEventListener("pointerup", this._onRelease);
    window.removeEventListener("pointercancel", this._onRelease);
    this._onRelease = null;
  }

  _onTick() {
    // Only the "x min ago" text moves on its own; redraw everything just when data changed.
    // A full redraw at least hourly too, so photos older than photo_hours go back to the face.
    const sig = this._signature();
    const hour = Math.floor(Date.now() / 3600e3);
    if (this._pending || sig !== this._sig || hour !== this._hour) {
      this._sig = sig;
      this._hour = hour;
      return this._render();
    }
    this.shadowRoot?.querySelectorAll("[data-ago]").forEach((el) => (el.textContent = ago(el.dataset.ago)));
  }

  set hass(hass) {
    this._hass = hass;
    const sig = this._signature();
    if (sig !== this._sig) {
      this._sig = sig;
      this._render();
    }
  }

  getCardSize() {
    return 10;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  static getStubConfig() {
    return { sections: SECTIONS.map((s) => s.value).filter((v) => v !== "scan") }; // shown ticked in the editor
  }

  static getConfigForm() {
    return {
      schema: [
        { name: "title", selector: { text: {} } },
        { name: "sections", selector: { select: { multiple: true, options: SECTIONS } } },
        { name: "hide", selector: { device: { multiple: true, filter: { integration: DOMAIN } } } },
        { name: "others", selector: { device: { multiple: true, filter: { integration: DOMAIN } } } },
        {
          name: "order",
          selector: {
            select: {
              mode: "dropdown",
              options: [
                { value: "recent", label: "Most recently seen first" },
                { value: "name", label: "Alphabetical" },
              ],
            },
          },
        },
        {
          type: "grid",
          name: "",
          schema: [
            { name: "columns", selector: { number: { min: 1, max: 6, mode: "box" } } },
            { name: "photo_height", selector: { number: { min: 60, max: 400, step: 10, mode: "box", unit_of_measurement: "px" } } },
            { name: "review_limit", selector: { number: { min: 1, max: 40, mode: "box" } } },
            { name: "photo_hours", selector: { number: { min: 0, max: 720, mode: "box", unit_of_measurement: "h" } } },
          ],
        },
      ],
      computeLabel: (s) =>
        ({
          title: "Title",
          sections: "Sections",
          hide: "Hide these animals or cameras",
          others: "Show under Also seen",
          order: "Animal order",
          columns: "Animal columns",
          photo_height: "Photo height",
          review_limit: "Sightings to review at once",
          photo_hours: "Photo shows for (0 = always)",
        })[s.name],
      computeHelper: (s) =>
        ({
          sections: "Empty: all of them except Scan a folder.",
          hide: "Animals or cameras to leave out.",
          others: "These animals move from the main row to the Also seen row below it, with any unknown cats.",
          order: "Default: most recently seen first.",
        })[s.name],
    };
  }

  // --- data ------------------------------------------------------------------------
  _devices() {
    const hass = this._hass;
    const byDevice = {};
    const alerts = [];  // the alert list's switches: many share the one key
    for (const entry of Object.values(hass.entities || {})) {
      if (entry.platform !== DOMAIN || !entry.device_id) continue;
      if (entry.translation_key === "alert") alerts.push(entry.entity_id);
      else (byDevice[entry.device_id] ||= {})[entry.translation_key] = entry.entity_id;
    }
    const hidden = new Set(this._config.hide || []);
    const out = { animals: [], cameras: [], hub: null, alerts };
    for (const [id, keys] of Object.entries(byDevice)) {
      const device = hass.devices?.[id];
      if (!device) continue;
      const item = { id, name: device.name_by_user || device.name, keys };
      if (keys.night_summary) out.hub = item;
      else if (hidden.has(id)) continue;
      else if (keys.last_detection) {
        // A camera's entities live on the camera's own device; use our name for it.
        item.name = this._state(keys.last_detection)?.attributes?.camera_name || item.name;
        out.cameras.push(item);
      }
      else if (keys.last_seen) out.animals.push(item);
      // Anything else (a phone carrying a person's critical switch) isn't shown here.
    }
    for (const list of [out.animals, out.cameras]) list.sort((a, b) => a.name.localeCompare(b.name));
    if (this._config.order !== "name") {
      // On camera now first, then the most recently seen; never-seen animals last.
      const rank = (a) => {
        if (this._state(a.keys.on_camera)?.state === "on") return Infinity;
        const t = new Date(this._state(a.keys.last_seen)?.state).getTime();
        return Number.isNaN(t) ? -Infinity : t;
      };
      out.animals.sort((a, b) => rank(b) - rank(a) || a.name.localeCompare(b.name));
    }
    return out;
  }

  _reasons(d) {
    // What a photo with no animal can show (Person, Car, ...): the hub lists them.
    const r = d.hub?.keys.to_review ? this._state(d.hub.keys.to_review)?.attributes?.reasons : null;
    return Array.isArray(r) ? r : [];
  }

  _answers(d) {
    // Everything a sighting can be, the most recently picked here or seen first. The hub lists
    // your animals and every wildlife kind; older versions fall back to those seen so far.
    const choices = d.hub?.keys.to_review ? this._state(d.hub.keys.to_review)?.attributes?.choices : null;
    const kinds = d.hub?.keys.wildlife ? this._state(d.hub.keys.wildlife)?.attributes?.kinds || {} : {};
    const names =
      Array.isArray(choices) && choices.length
        ? choices
        : [...new Set([...d.animals.map((x) => x.name), ...Object.keys(kinds)])];
    const when = picked();
    const seen = {};
    for (const a of d.animals) seen[a.name] = new Date(this._state(a.keys.last_seen)?.state).getTime();
    for (const [name, k] of Object.entries(kinds)) seen[name] = new Date(k?.last_seen).getTime();
    const at = (n) => Math.max(when[n] || 0, seen[n] || 0); // never seen or picked: they keep their order, last
    const all = ["Nothing", ...this._reasons(d), ...names];
    return all.map((n, i) => [n, i]).sort((a, b) => at(b[0]) - at(a[0]) || a[1] - b[1]).map(([n]) => n);
  }

  _signature() {
    if (!this._hass) return "";
    // The registry only changes when entities come or go: rebuild our list just then.
    const entities = this._hass.entities;
    if (!this._ids || entities !== this._entitiesRef) {
      this._entitiesRef = entities;
      this._ids = Object.values(entities || {})
        .filter((e) => e.platform === DOMAIN && SHOWN.has(e.translation_key))
        .map((e) => e.entity_id);
    }
    // Image entities get a new access token every few minutes; only a new picture (its state) counts.
    return this._ids
      .map((id) => {
        const s = this._hass.states[id];
        return `${id}:${id.startsWith("image.") ? s?.state : s?.last_updated}`;
      })
      .join("|");
  }

  _busy() {
    // A press in progress: a redraw now would swap the button under the finger, and the tap
    // could land on another sighting's. Typing, or a list that's open: a redraw would undo it.
    // (At most 30 s, see _render: a list closed without choosing stays focused.)
    if (this._pressing) return true;
    if (this._leaving?.size) return true; // an answered card is on its way out
    const el = this.shadowRoot?.activeElement;
    return !!(el && !el.disabled && el.matches("input, textarea, select"));
  }

  // What has the keyboard focus, so a redraw can give it back (the redraw replaces every element).
  _focused() {
    const el = this.shadowRoot?.activeElement;
    if (!el) return null;
    const data = [...el.attributes].filter((a) => a.name.startsWith("data-") && a.name !== "data-ago");
    let caret = null;
    try {
      if (el.matches("input, textarea") && el.selectionStart != null) caret = [el.selectionStart, el.selectionEnd];
    } catch (e) {}
    if (data.length)
      return { sel: el.tagName.toLowerCase() + data.map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join(""), caret };
    if (el.classList.contains("foldbtn")) return { title: el.textContent.split(" · ")[0].trim() };
    return null;
  }

  _refocus(was) {
    if (!was || this._zoom) return;
    const root = this.shadowRoot;
    const el = was.sel
      ? root.querySelector(was.sel)
      : [...root.querySelectorAll(".foldbtn")].find((b) => b.textContent.split(" · ")[0].trim() === was.title);
    if (!el || el.disabled) return;
    el.focus({ preventScroll: true });
    try {
      if (was.caret) el.setSelectionRange(was.caret[0], was.caret[1]);
    } catch (e) {}
  }

  _resume() {
    // Run the redraw that was held back, once nothing is focused or being pressed.
    if (this._pending && !this._pressing) this._render();
  }

  _state(id) {
    return id ? this._hass.states[id] : undefined;
  }

  // --- render ----------------------------------------------------------------------
  _render(force) {
    if (!this._hass || !this._config) return;
    // Held back while the user is busy; runs when they leave the field or close the frame,
    // or after 30 s regardless (what they typed is carried over).
    if (!force && this._busy() && !(this._pending && Date.now() - this._pendingSince > 30000)) {
      if (!this._pending) this._pendingSince = Date.now();
      this._pending = true;
      return;
    }
    this._pending = false;
    const root = this.shadowRoot;
    const focused = this._focused();
    const typing = root?.querySelector("[data-note-text]");
    if (typing && this._note) this._note.text = typing.value;
    const about = root?.querySelector("[data-note-about]");
    if (about && this._note) this._note.pick = about.value;
    const folderInput = root?.querySelector("input[data-folder]");
    if (folderInput) this._scanFolder = folderInput.value;
    const typedBox = root?.querySelector("input[data-type-sid]");
    if (typedBox) {
      this._typedText = typedBox.value;
      this._typedFocus = this._typedFocus || root.activeElement === typedBox;
    }
    const show =new Set(this._config.sections || []);
    const d = this._devices();
    const parts = [];
    this._undoHtml = ""; // set by To review, shown over the page
    if (show.has("review") && d.hub?.keys.to_review) parts.push(this._review(d), this._needBox(d));
    const unknownSeen = Object.keys(this._state(d.hub?.keys.wildlife)?.attributes?.unknown || {}).length;
    if (show.has("animals") && (d.animals.length || unknownSeen)) parts.push(this._animals(d.animals, d.hub));
    else if (show.has("animals") && d.hub)
      parts.push(`<div class="section"><h2>Animals</h2><div class="muted">Add animals with Add animal on the Neighborhood Watch integration page.</div></div>`);
    // The shorter sections sit side by side on wide screens instead of each taking a row.
    const side = [];
    if (show.has("wildlife") && d.hub?.keys.wildlife) side.push(this._wildlife(d.hub));
    if (show.has("summary") && d.hub) side.push(this._summary(d.hub));
    if (show.has("recent") && d.cameras.length) side.push(this._recent(d.cameras));
    if (show.has("switches")) side.push(this._switches(d));
    // Scanning needs a detector: shown when asked for, or (on the default sections) once a scan has run.
    const scan = this._state(d.hub?.keys.last_scan);
    const scanned = scan && !["unknown", "unavailable"].includes(scan.state);
    if (scan && (show.has("scan") || (scanned && !this._sectionsSet))) side.push(this._scan(d.hub));
    const filled = side.filter(Boolean);
    if (filled.length) parts.push(`<div class="side">${filled.join("")}</div>`);
    if (show.has("activity") && d.hub) parts.push(this._activityList(d));

    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      // Leaving a field mid-press (tapping Scan or Save) waits for the click to land first.
      this.shadowRoot.addEventListener("pointerdown", () => (this._pressing = true));
      this.shadowRoot.addEventListener("focusout", () => setTimeout(() => this._resume()));
      // Enter or Space on a tappable picture, row or title works like a tap.
      this.shadowRoot.addEventListener("keydown", (ev) => {
        const el = ev.target;
        if ((ev.key !== "Enter" && ev.key !== " ") || el.tagName === "BUTTON" || el.getAttribute?.("role") !== "button") return;
        ev.preventDefault();
        el.click();
      });
    }
    const cols = Math.max(1, Math.min(6, Math.round(Number(this._config.columns)) || 3));
    const ph = Math.max(60, Math.min(400, Math.round(Number(this._config.photo_height)) || 140));
    if (this._styleKey !== `${cols}|${ph}`) {
      this._styleKey = `${cols}|${ph}`;
      this._style = STYLE.replace("__COLS__", cols).replace("__SMALLCOLS__", Math.min(cols, 2)).replace("__PH__", ph);
    }
    // Hold the card's height while it redraws and its pictures load, so the page doesn't
    // jump (scroll position snaps back when the card briefly gets shorter).
    const held = this.offsetHeight;
    if (held && force) {
      this.style.minHeight = `${held}px`;
      clearTimeout(this._release);
      this._release = setTimeout(() => (this.style.minHeight = ""), 1500);
    }
    // The frame (style, title, an empty body, a place for the enlarged photo) is built once.
    // Each section then sits in a holder of its own and is replaced only when its HTML
    // changed: an update to one animal doesn't rebuild To review (photos don't blink, an
    // open list stays open, sprites keep playing).
    const sr = this.shadowRoot;
    const frame = `<style>${this._style}</style>
      <ha-card>
        <div class="whole${this._config.fold === false ? " nofold" : ""}">
          ${this._config.hide_title ? "" : `<h2 class="title">${esc(this._config.title || "Neighborhood Watch")}</h2>`}
          <div class="inner"></div>
        </div>
      </ha-card><div class="allhost"></div><div class="notehost"></div><div class="lbhost"></div>`;
    let titles = [];
    if (this._frame !== frame || !sr.querySelector(".inner")) {
      this._stopSprites?.();
      this._frame = frame;
      sr.innerHTML = frame;
      this._parts = null;
      this._lbHtml = "";
      this._allKey = "";
      this._noteHtml = "";
      sr.querySelector(".allhost").addEventListener("keydown", (ev) => {
        if (ev.key === "Escape" && this._all && !this._zoom) this._closeAll();
      });
      titles = [...sr.querySelectorAll(".whole > h2")];
    }
    const inner = sr.querySelector(".inner");
    const list = parts.filter(Boolean);
    if (!list.length)
      list.push(
        this._sectionsSet && !(this._config.sections || []).length
          ? `<div class="empty">No sections are picked in this card's settings.</div>`
          : `<div class="empty">${esc(this._config.empty || "Nothing to show yet. On the Neighborhood Watch integration page, add cameras under Configure → Cameras and animals with Add animal.")}</div>`
      );
    // "x min ago" moves on its own (the minute tick updates it in place): not a change.
    const keys = list.map((html) => html.replace(/(<span data-ago="[^"]*">)[^<]*/g, "$1"));
    const changed = [];
    if (!this._parts || this._parts.length !== keys.length || inner.children.length !== keys.length) {
      this._stopSprites?.();
      inner.innerHTML = list.map(() => `<div class="part"></div>`).join("");
      [...inner.children].forEach((holder, i) => {
        holder.innerHTML = list[i];
        changed.push(holder);
      });
    } else {
      keys.forEach((key, i) => {
        if (key === this._parts[i]) return;
        const holder = inner.children[i];
        holder._stop?.();
        holder.innerHTML = list[i];
        changed.push(holder);
      });
    }
    this._parts = keys;
    // The full-screen list is a holder of its own, outside the card, rebuilt only when it changes.
    const allKey = (this._allHtml || "").replace(/(<span data-ago="[^"]*">)[^<]*/g, "$1");
    if (allKey !== this._allKey) {
      this._allKey = allKey;
      const host = sr.querySelector(".allhost");
      host.innerHTML = this._allHtml || "";
      if (this._allHtml) changed.push(host);
    }
    // Undo and the note offer float over the page (and the full-screen list): nothing under them moves.
    const bars = this._undoHtml + this._noteBox();
    const note = bars && `<div class="floats">${bars}</div>`;
    if (note !== this._noteHtml) {
      this._noteHtml = note;
      const host = sr.querySelector(".notehost");
      host.innerHTML = note;
      changed.push(host);
    }
    sr.querySelector(".allpanel")?.classList.toggle("noted", !!note);
    sr.querySelector(".allpanel")?.classList.toggle("noted2", !!(this._undoHtml && this._noteBox()));
    for (const holder of changed) holder._stop = NWSprites.mountSprites(holder);
    this._stopSprites = () => inner.querySelectorAll(".part").forEach((holder) => holder._stop?.());
    // Everything below wires up only what was just (re)built.
    const all = (sel) => changed.flatMap((holder) => [...holder.querySelectorAll(sel)]);
    const one = (sel) => all(sel)[0];
    this._checkInfrared();
    // Every section folds: tap its title. "To review" starts folded; choices are remembered.
    const tappable = (el) => {
      el.tabIndex = 0;
      el.setAttribute("role", "button");
    };
    // fold: false (the sidebar page's review list): nothing folds, whatever was saved.
    if (this._config.fold !== false) [...all(".section > h2"), ...titles].forEach((h) => {
      const key = h.textContent.split(" · ")[0].trim();
      if (this._folded().has(key)) h.parentElement.classList.add("folded");
      // The title stays a heading (screen readers jump between headings); the button is inside it.
      const btn = document.createElement("span");
      btn.className = "foldbtn";
      btn.append(...h.childNodes);
      h.append(btn);
      tappable(btn);
      btn.setAttribute("aria-expanded", String(!this._folded().has(key)));
      h.addEventListener("click", () => {
        const folded = this._folded();
        folded.has(key) ? folded.delete(key) : folded.add(key);
        try {
          localStorage.setItem(FOLD_KEY, JSON.stringify([...folded]));
        } catch (e) {}
        btn.setAttribute("aria-expanded", String(!h.parentElement.classList.toggle("folded")));
      });
    });
    all("[data-more]").forEach((el) => {
      tappable(el);
      el.addEventListener("click", () => this._more(el.dataset.more));
    });
    one("[data-actmore]")?.addEventListener("click", () => {
      this._actShown = (this._actShown || ACT_PAGE) + ACT_PAGE;
      this._render(true);
    });
    one("[data-showall]")?.addEventListener("click", () => {
      this._all = true;
      this._focusAll = true;
      this._render(true);
    });
    one("[data-allclose]")?.addEventListener("click", () => this._closeAll());
    if (this._focusAll && one("[data-allclose]")) {
      this._focusAll = false;
      one("[data-allclose]").focus();
    }
    all("[data-toggle]").forEach((el) =>
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        this._hass.callService("switch", "toggle", { entity_id: el.dataset.toggle });
      })
    );
    const undoBtn = one("[data-undo]");
    if (undoBtn)
      undoBtn.addEventListener("click", () => {
        undoBtn.disabled = true;
        // The undone sighting comes back to the list: stop hiding it (and turn its buttons back on).
        const show = (id) => {
          if (!id) return;
          this._hidden.delete(String(id));
          this._answered.delete(String(id));
        };
        show(this._state(this._devices().hub?.keys.to_review)?.attributes?.last_answer?.id);
        this._note = null;
        Promise.resolve(this._hass.callService(DOMAIN, "undo_last_answer", {}, undefined, true, true))
          .then((r) => show(r?.response?.undone))
          .catch((err) => alert(`Not undone: ${err.message || err}`))
          .finally(() => {
            this._parts = null; // everything again: the button was turned off by hand
            this._noteHtml = null;
            this._render(true);
          });
      });
    one("[data-undo-close]")?.addEventListener("click", () => {
      this._undoDismissed = this._undoAt;
      this._render(true);
    });
    all("[data-answer]").forEach((el) =>
      el.addEventListener("click", () => {
        el.disabled = true;
        this._answer(el.dataset.sid, el.dataset.answer);
      })
    );
    all("select[data-sid]").forEach((el) =>
      el.addEventListener("change", () => {
        if (!el.value) return;
        if (el.value === TYPE_IT) {
          // Not on the list: type it instead.
          this._typing = el.dataset.sid;
          this._typedText = "";
          this._typedMsg = "";
          this._render(true);
          this.shadowRoot.querySelector("input[data-type-sid]")?.focus();
          return;
        }
        el.disabled = true;
        this._answer(el.dataset.sid, el.value);
      })
    );
    const typed = one("input[data-type-sid]");
    if (typed) {
      typed.value = this._typedText || "";
      if (this._typedFocus) {
        this._typedFocus = false;
        typed.focus();
      }
      typed.addEventListener("input", () => (this._typedText = typed.value));
      const send = () => {
        let v = typed.value.trim();
        if (!v) return typed.focus();
        const word = v.toLowerCase().replace(/[.!?]+$/, "");
        if (["none", "nothing"].includes(word)) v = "Nothing";
        else if (TYPED_RESERVED.includes(word)) {
          // These are answers of their own, not an animal's name.
          this._typedMsg = "Use the buttons for that.";
          this._typedText = typed.value;
          this._typedFocus = true;
          return this._render(true);
        }
        close();
        this._answer(typed.dataset.typeSid, v);
      };
      const close = () => {
        this._typing = null;
        this._typedText = "";
        this._typedMsg = "";
      };
      typed.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") send();
        else if (ev.key === "Escape") {
          ev.stopPropagation();
          close();
          this._render(true);
        }
      });
      one("[data-type-ok]")?.addEventListener("click", send);
      one("[data-type-cancel]")?.addEventListener("click", () => {
        close();
        this._render(true);
      });
    }
    const noteSave = one("[data-note-save]");
    if (noteSave)
      noteSave.addEventListener("click", () => {
        const text = (this.shadowRoot.querySelector("[data-note-text]")?.value || "").trim();
        const [kind, name] = (this.shadowRoot.querySelector("[data-note-about]")?.value || "").split("|");
        if (!text || !name) return;
        noteSave.disabled = true;
        Promise.resolve(this._hass.callService(DOMAIN, "add_note", { note: text, [kind]: name }))
          .then(() => {
            this._note = null;
            this._render(true);
          })
          .catch((err) => {
            noteSave.disabled = false;
            alert(`Note not saved: ${err.message || err}`);
          });
      });
    one("[data-note-open]")?.addEventListener("click", () => {
      if (!this._note) return;
      this._note.open = true;
      this._render(true);
      this.shadowRoot.querySelector("[data-note-text]")?.focus();
    });
    const noteSkip = one("[data-note-skip]");
    if (noteSkip)
      noteSkip.addEventListener("click", () => {
        this._note = null;
        this._render(true);
      });
    all("[data-box-draw]").forEach((el) =>
      el.addEventListener("click", () => {
        this._openNeed(el.dataset.boxDraw);
        this._render(true);
      })
    );
    all("[data-box-skip]").forEach((el) =>
      el.addEventListener("click", () => {
        el.disabled = true;
        this._markNeed(el.dataset.boxSkip, { skip: true });
        this._render(true);
      })
    );
    this._loadFrames(all("img[data-frame]"));
    // Opened from an alert's "Other…" button (page#review): open To review and show it, once.
    if (location.hash === "#review" && !this._reviewShown) {
      const h = [...this.shadowRoot.querySelectorAll(".section > h2")].find((x) => x.textContent.startsWith("To review"));
      if (h) {
        this._reviewShown = true;
        h.parentElement.classList.remove("folded");
        h.querySelector(".foldbtn")?.setAttribute("aria-expanded", "true");
        setTimeout(() => h.scrollIntoView({ behavior: "smooth", block: "start" }), 300);
      }
    } else if (location.hash !== "#review") this._reviewShown = false;
    // Pictures that enlarge when tapped.
    all("[data-zoom]").forEach((el) => {
      tappable(el);
      el.addEventListener("click", () => {
        this._zoom = el.dataset.zoom;
        this._zoomAlt = el.alt;
        this._lb = null;
        this._render(true);
      });
    });
    // The enlarged photo, rebuilt only when it opens, closes or changes mode.
    const lightbox = this._lightbox();
    if (lightbox !== this._lbHtml) {
      this._lbHtml = lightbox;
      const host = sr.querySelector(".lbhost");
      host.innerHTML = lightbox;
      this._loadFrames([...host.querySelectorAll("img[data-frame]")]);
      this._wireLightbox();
    }
    this._refocus(focused);
    // Sections left as they were still show the right "x min ago".
    sr.querySelectorAll("[data-ago]").forEach((el) => (el.textContent = ago(el.dataset.ago)));
    const scanButton = one("[data-scan]");
    if (scanButton)
      scanButton.addEventListener("click", () => {
        const input = this.shadowRoot.querySelector("input[data-folder]");
        const folder = (input?.value || "").trim();
        if (!folder) return;
        this._scanFolder = folder;
        scanButton.disabled = true;
        Promise.resolve(this._hass.callService(DOMAIN, "scan", { folder }))
          .catch((err) => alert(err.message || err))
          .finally(() => (scanButton.disabled = false));
      });
  }

  _folded() {
    if (!this._foldSet) {
      let saved = null;
      try {
        saved = JSON.parse(localStorage.getItem(FOLD_KEY) || "null");
      } catch (e) {}
      this._foldSet = new Set(saved || ["To review", "Needs a box"]);
    }
    return this._foldSet;
  }
}

Object.assign(NeighborhoodWatchCard.prototype, photoMethods, reviewMethods, sectionMethods);

if (!customElements.get("neighborhood-watch-card")) customElements.define("neighborhood-watch-card", NeighborhoodWatchCard);
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "neighborhood-watch-card")) window.customCards.push({
  type: "neighborhood-watch-card",
  name: "Neighborhood Watch",
  description: "Your animals, wildlife, last night and recent sightings, with Right / Not sure / Other buttons.",
  preview: true,
  documentationURL: "https://github.com/b2dmx/neighborhood-watch",
});
