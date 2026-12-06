// To review: the list, answering, and the note offered after a correction.
// Methods of the card (added to it in neighborhood-watch-card.js).
// Fetched with this file's version, so an update always brings all of the card's files.
const VERSION = new URL(import.meta.url).search;
const { DOMAIN, esc, ago, clock, seenText, UNDO_MS, TYPE_IT, listedAs, PICKED_KEY, picked, needsBox } = await import(new URL("./neighborhood-watch-card-shared.js" + VERSION, import.meta.url).href);

// Material 3 motion: leaving speeds up (250 ms), moving settles in (400 ms).
const EXIT = { duration: 250, easing: "cubic-bezier(0.3, 0, 0.8, 0.15)", fill: "forwards" };
const MOVE = { duration: 400, easing: "cubic-bezier(0.05, 0.7, 0.1, 1)" };
const FADE = { duration: 250, easing: "cubic-bezier(0.2, 0, 0, 1)" };
const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function shrinkAway(card) {
  const grid = card.parentElement;
  const box = card.getBoundingClientRect();
  // Alone in its row (a phone, or the last row): its height and the gap above or below close too.
  const alone = [...grid.children].every((c) => c === card || Math.abs(c.getBoundingClientRect().top - box.top) > 1);
  const from = { opacity: 1, transform: "scale(1)" };
  const to = { opacity: 0, transform: "scale(0.9)" };
  if (alone) {
    const style = getComputedStyle(card);
    const gap = parseFloat(getComputedStyle(grid).rowGap) || 0;
    const side = grid.children.length < 2 ? null : card === grid.firstElementChild ? "marginBottom" : "marginTop";
    Object.assign(from, { height: `${box.height}px`, minHeight: "0px", paddingTop: style.paddingTop, paddingBottom: style.paddingBottom, marginTop: "0px", marginBottom: "0px" });
    Object.assign(to, { height: "0px", minHeight: "0px", paddingTop: "0px", paddingBottom: "0px", marginTop: "0px", marginBottom: "0px" });
    if (side) to[side] = `-${gap}px`;
    card.style.overflow = "hidden";
  }
  card.style.pointerEvents = "none";
  card.inert = true;
  // A page in the background may not run the animation: never wait on it for long.
  return Promise.race([card.animate([from, to], EXIT).finished.catch(() => {}), new Promise((done) => setTimeout(done, 400))]);
}

export const reviewMethods = {
  _answer(sid, answer) {
    sid = String(sid);
    const d = this._devices();
    const items = this._state(d.hub?.keys.to_review)?.attributes?.items || [];
    const it = items.find((x) => String(x.id) === sid);
    const was = it || this._activityItem(sid);
    const chosen = answer === "right" ? was?.animal : needsBox(answer) || answer === "Nothing" ? answer : null;
    if (chosen) {
      try {
        localStorage.setItem(PICKED_KEY, JSON.stringify({ ...picked(), [chosen]: Date.now() }));
      } catch (e) {}
    }
    // It was said to be empty and wasn't: the photo opens for a box around what is there.
    if (["Nothing", "No answer"].includes(was?.animal) && needsBox(answer) && !was.v && !this._boxed.has(sid)) {
      this._zoom = this._boxFor = sid;
      this._boxName = answer;
      this._zoomAlt = `Sighting: ${answer} at ${was.where}`;
      this._lb = null;
      this._marking = true;
    }
    // Remembered so its buttons stay off (Recent detections keeps showing the sighting).
    this._answered.add(sid);
    // Gone from To review (after its card has left the screen), until it leaves the list; Home
    // Assistant catches up in the background.
    const cards = it && !reducedMotion() ? [...this.shadowRoot.querySelectorAll(`.rev[data-rev="${CSS.escape(sid)}"]`)] : [];
    if (it) {
      this._cleared = true; // if that was the last one, the section says so
      if (cards.length) this._leaving.set(sid, listedAs(it));
      else this._hidden.set(sid, listedAs(it));
    }
    // Answered while the list is that long: keep only the newest few hundred.
    for (const old of this._answered) if (this._answered.size > 200) this._answered.delete(old);
    // A note being written stays as it is; otherwise the offer follows the latest correction.
    if (!this._note?.open) this._note = this._noteFor(d, was, answer) || this._note;
    this._render(true);
    if (cards.length) this._leave(sid, cards);
    Promise.resolve(this._hass.callService(DOMAIN, "correct", { answer, sighting_id: sid })).catch((err) => {
      this._answered.delete(sid);
      this._hidden.delete(sid);
      this._leaving.delete(sid);
      this._parts = null;
      this._render(true);
      alert(`Answer not saved: ${err.message || err}`);
    });
  },

  // An answered card fades and shrinks away, closing its space when it has a row to itself;
  // only then is it taken out, and what follows slides to its new place.
  async _leave(sid, cards) {
    await Promise.all(cards.map(shrinkAway));
    const was = this._leaving.get(sid);
    if (was === undefined) return; // the answer wasn't saved: the card is back already
    this._leaving.delete(sid);
    this._hidden.set(sid, was);
    // Several answered quickly: redraw once, when the last has gone (a redraw would cut them off).
    if (!this._leaving.size) this._slide(() => this._render(true));
  },

  // Redraw, then move each card and section from where it was to where it is now (FLIP).
  _slide(redraw) {
    const spots = () => {
      const out = new Map();
      for (const el of this.shadowRoot.querySelectorAll(".rev[data-rev]")) out.set(`card ${el.dataset.rev}`, el);
      this.shadowRoot.querySelectorAll(".inner > .part").forEach((part, i) =>
        [...part.children].forEach((el, k) => {
          if (!el.querySelector(".revgrid, .revempty")) out.set(`section ${i} ${k}`, el);
        })
      );
      return out;
    };
    const before = new Map([...spots()].map(([key, el]) => [key, el.getBoundingClientRect()]));
    const said = !!this.shadowRoot.querySelector(".revempty");
    redraw();
    for (const [key, el] of spots()) {
      const was = before.get(key);
      if (!was) {
        if (key.startsWith("card ")) el.animate([{ opacity: 0 }, { opacity: 1 }], FADE);
        continue;
      }
      const now = el.getBoundingClientRect();
      const [x, y] = [was.left - now.left, was.top - now.top];
      if (Math.abs(x) > 1 || Math.abs(y) > 1)
        el.animate([{ transform: `translate(${x}px, ${y}px)` }, { transform: "none" }], MOVE);
    }
    if (!said) this.shadowRoot.querySelector(".revempty")?.animate([{ opacity: 0 }, { opacity: 1 }], FADE);
  },

  // A mistake fixed: the note box that offers to tell the AI, where it will use it.
  _noteFor(d, it, answer) {
    if (["right", "unsure"].includes(answer) || !it) return null;
    // Notes are about an animal or a camera; wildlife kinds can't hold one.
    const known = new Set(d.animals.map((x) => x.name));
    const about = [];
    if (answer !== "wrong" && known.has(answer)) about.push(["animal", answer, `${answer}: how to recognise them`]);
    if (known.has(it.animal) && it.animal !== answer) about.push(["animal", it.animal, `${it.animal}: how to tell them apart`]);
    if (d.cameras.some((c) => c.name === it.where)) about.push(["camera", it.where, `${it.where} camera: what's in this view`]);
    return about.length ? { said: it.animal, was: answer === "wrong" ? "not that" : answer, about, text: "" } : null;
  },

  _noteBox() {
    const n = this._note;
    if (!n) return "";
    if (!n.open)
      return `<div class="note slim" role="status"><span>Add a note so it doesn't happen again?</span>
        <button class="mini" data-note-skip title="No thanks" aria-label="No thanks">✕</button><button class="chip" data-note-open>Add note</button></div>`;
    const opts = n.about
      .map(([k, name, label]) => {
        const sel = n.pick === `${k}|${name}` ? " selected" : "";
        return `<option value="${k}|${esc(name)}"${sel}>${esc(label)}</option>`;
      })
      .join("");
    return `<div class="note">
        <div><b>Add a note so it doesn't happen again?</b> <span class="muted">The AI said ${esc(n.said)}; it was ${esc(n.was)}.</span></div>
        <select data-note-about>${opts}</select>
        <textarea data-note-text rows="2" placeholder="e.g. looks very bright under strong infrared">${esc(n.text || "")}</textarea>
        <div class="acts end"><button class="chip" data-note-skip>No thanks</button><button class="chip" data-note-save>Save note</button></div>
      </div>`;
  },

  _closeAll() {
    this._all = false;
    this._render(true);
    this.shadowRoot.querySelector("[data-showall]")?.focus({ preventScroll: true });
  },

  // Answered photos training can't use until the animal is boxed (and not boxed here yet).
  _needItems(d) {
    const listed = this._state(d.hub?.keys.to_review)?.attributes?.need_box?.items || [];
    return listed.filter((it) => !this._boxed.has(String(it.id)));
  },

  _needBox(d) {
    const need = this._state(d.hub?.keys.to_review)?.attributes?.need_box;
    const items = this._needItems(d);
    if (!items.length) return "";
    const total = need.total - (need.items.length - items.length);
    const rows = items.slice(0, this._config.review_limit || 6).map((it) => {
      const sid = esc(it.id);
      return `<div class="rev" data-need="${sid}">
          <img class="thumb" data-frame="${sid}" data-small="1" data-box-draw="${sid}" alt="${esc(it.name)} at ${esc(it.where)}" title="Tap to draw a box" role="button" tabindex="0">
          <div class="revname"><b>${esc(it.name)}</b></div>
          <div class="muted small">${esc(it.where)} · <span data-ago="${esc(it.time)}">${ago(it.time)}</span></div>
          ${it.why === "spot" ? `<div class="small why">It often sees an animal here when there isn't one: check the box is on the animal.</div>` : ""}
          <div class="acts end"><button class="chip" data-box-skip="${sid}">Can't box it</button><button class="chip" data-box-draw="${sid}">Draw box</button></div>
        </div>`;
    });
    return `<div class="section"><h2>Needs a box · ${total}</h2><div class="muted small">Training skips these until the animal is boxed.</div><div class="revgrid">${rows.join("")}</div></div>`;
  },

  // The photo, ready for a box around the animal; saving it moves on to the next one.
  _openNeed(sid) {
    const it = this._needItems(this._devices()).find((x) => String(x.id) === String(sid));
    if (!it) return false;
    this._zoom = this._boxFor = String(sid);
    this._queue = true;
    this._boxName = it.name;
    this._zoomAlt = `${it.name} at ${it.where}`;
    this._lb = this._marked = this._markBox = null;
    this._marking = true;
    const next = this._needItems(this._devices()).find((x) => String(x.id) !== String(sid));
    if (next) this._preload(String(next.id));
    return true;
  },

  // A box (or "can't box it") for a listed photo: gone from the list at once.
  _markNeed(sid, data) {
    sid = String(sid);
    this._boxed.add(sid);
    Promise.resolve(this._hass.callService(DOMAIN, "mark_animal", { sighting_id: sid, ...data })).then(() => {
      this._actStamp = null; // its small picture changed
      this._render();
    }).catch((err) => {
      this._boxed.delete(sid);
      alert(`Not saved: ${err.message || err}`);
      this._render(true);
    });
  },

  // From the enlarged photo: save what was decided and open the next one waiting.
  _nextNeed(data) {
    this._markNeed(this._zoom, data);
    const next = this._needItems(this._devices())[0];
    if (next && this._openNeed(next.id)) this._render(true);
    else this._closeLightbox();
  },

  _review(d) {
    this._allHtml = "";
    const s = this._state(d.hub.keys.to_review);
    const listed = s?.attributes?.items || [];
    // Answered here but not yet gone from the sensor: hidden already. Forget the ones that
    // have left the list, and show again any that is listed differently now (it's still waiting).
    const byId = new Map(listed.map((it) => [String(it.id), it]));
    for (const [id, was] of this._hidden) {
      const now = byId.get(id);
      if (!now || listedAs(now) !== was) this._hidden.delete(id);
    }
    const items = listed.filter((it) => !this._hidden.has(String(it.id)));
    // The last answer (from here or a phone) is offered back for a minute.
    const la = s?.attributes?.last_answer;
    const said = { right: "Right", unsure: "Not sure", other: "Other", wrong: "Wrong" };
    const left_ms = la ? UNDO_MS - (Date.now() - new Date(la.at).getTime()) : 0;
    clearTimeout(this._undoTimer);
    if (left_ms > 0 && this._undoDismissed !== la.at) {
      this._undoAt = la.at;
      this._undoHtml =
        `<div class="note slim undo" role="status"><span>Last answer: ${esc(la.where || "")} · ${esc(said[String(la.answer).toLowerCase()] || la.answer)}</span>` +
        `<button class="mini" data-undo-close title="Close" aria-label="Close">✕</button><button class="chip" data-undo aria-label="Undo the last answer">Undo</button></div>`;
      this._undoTimer = setTimeout(() => this._render(true), left_ms + 50);
    }
    // Nothing to review: no section, except right after the last one was answered here.
    if (!items.length) {
      this._all = false;
      return this._cleared ? `<div class="section"><h2>To review</h2><div class="muted revempty">Nothing waiting</div></div>` : "";
    }
    const limit = this._config.review_limit || 6;
    const names = this._answers(d);
    const options =
      names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("") +
      `<option value="${TYPE_IT}">Something else (type it)…</option>`;
    const suggest = `<datalist id="nw-names">${names.map((n) => `<option value="${esc(n)}">`).join("")}</datalist>`;
    const rowHtml = (it) => {
      const sid = esc(it.id);
      const pick =
        this._typing === String(it.id)
          ? `<input class="typed" data-type-sid="${sid}" list="nw-names" placeholder="What was it?" aria-label="What was it?">` +
            `<button class="mini" data-type-cancel title="Cancel" aria-label="Cancel">✕</button>` +
            `<button class="mini" data-type-ok title="Save" aria-label="Save">✓</button>`
          : // "No answer" (no AI could look): nothing to agree with, only what it was.
            `<select data-sid="${sid}" aria-label="It was"><option value="">It was…</option>${options}</select>
            <button class="mini" data-answer="unsure" data-sid="${sid}" title="Not sure" aria-label="Not sure">?</button>
            ${it.animal === "No answer" ? "" : `<button class="mini" data-answer="right" data-sid="${sid}" title="Right" aria-label="Right">✓</button>`}`;
      return `<div class="rev" data-rev="${sid}">
          <img class="thumb" data-frame="${sid}" data-crop="1"${it.v ? ` data-v="${esc(it.v)}"` : ""} data-zoom="${sid}" alt="Sighting: ${esc(it.animal)} at ${esc(it.where)}" title="Tap to enlarge">
          <div class="revname"${it.disagree ? ` title="The AI said nothing is there, but the detector saw an animal. Which is it?"` : ""}><b>${esc(it.animal)}</b> <span class="muted">${it.disagree ? "· detector saw an animal" : esc(it.confidence)}${seenText(it)}</span></div>
          <div class="muted small">${esc(it.where)} · ${clock(it.time)} · <span data-ago="${esc(it.time)}">${ago(it.time)}</span></div>
          <div class="acts">${pick}</div>
          ${this._typing === String(it.id) && this._typedMsg ? `<div class="muted small" role="alert">${esc(this._typedMsg)}</div>` : ""}
        </div>`;
    };
    // While the full-screen list is open, the rows are only there (one set of inputs at a time).
    const rows = this._all ? [] : items.slice(0, limit).map(rowHtml);
    // The sensor lists at most 40; its state is the full count.
    const total = Number.isFinite(Number(s.state)) ? Number(s.state) : items.length;
    const left = total - (listed.length - items.length);
    const more =
      left > limit
        ? `<div class="muted">${left - limit} more after these. <button class="chip" data-showall>Show all ${left}</button></div>`
        : "";
    if (this._all)
      this._allHtml = `<div class="allpanel" role="dialog" aria-modal="true" aria-label="To review">
          <div class="allhead"><h2>To review · ${left}</h2><button class="allclose" data-allclose title="Close" aria-label="Close">✕</button></div>
          <div class="revgrid">${items.map(rowHtml).join("")}</div>
        </div>`;
    return `<div class="section"><h2>To review · ${left}</h2><div class="revgrid">${rows.join("")}</div>${more}${suggest}</div>`;
  },
};
