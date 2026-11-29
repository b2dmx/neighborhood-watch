// To review: the list, answering, and the note offered after a correction.
// Methods of the card (added to it in neighborhood-watch-card.js).
// Fetched with this file's version, so an update always brings all of the card's files.
const VERSION = new URL(import.meta.url).search;
const { DOMAIN, esc, ago, clock, seenText, UNDO_MS, TYPE_IT, listedAs } = await import(new URL("./neighborhood-watch-card-shared.js" + VERSION, import.meta.url).href);

export const reviewMethods = {
  _answer(sid, answer) {
    sid = String(sid);
    const d = this._devices();
    const items = this._state(d.hub?.keys.to_review)?.attributes?.items || [];
    const it = items.find((x) => String(x.id) === sid);
    // Remembered so its buttons stay off (Recent detections keeps showing the sighting).
    this._answered.add(sid);
    // Gone from To review at once, until it leaves the list; Home Assistant catches up in the background.
    if (it) this._hidden.set(sid, listedAs(it));
    // Answered while the list is that long: keep only the newest few hundred.
    for (const old of this._answered) if (this._answered.size > 200) this._answered.delete(old);
    // A note being written stays as it is; otherwise the offer follows the latest correction.
    if (!this._note?.open) this._note = this._noteFor(d, it || this._activityItem(sid), answer) || this._note;
    this._render(true);
    Promise.resolve(this._hass.callService(DOMAIN, "correct", { answer, sighting_id: sid })).catch((err) => {
      this._answered.delete(sid);
      this._hidden.delete(sid);
      this._parts = null;
      this._render(true);
      alert(`Answer not saved: ${err.message || err}`);
    });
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
    // Nothing to review: no section at all.
    if (!items.length) {
      this._all = false;
      return "";
    }
    const limit = this._config.review_limit || 6;
    const names = ["Nothing", ...this._reasons(d), ...this._names(d)];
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
      return `<div class="rev">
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
