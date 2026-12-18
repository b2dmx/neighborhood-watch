// A sighting's photo: loading it, and the enlarged view with its answers and boxes.
// Methods of the card (added to it in neighborhood-watch-card.js).
// Fetched with this file's version, so an update always brings all of the card's files.
const VERSION = new URL(import.meta.url).search;
const { DOMAIN, SIGNED, SIGNING, esc, TYPE_IT, keepSigned, useBoot } = await import(new URL("./neighborhood-watch-card-shared.js" + VERSION, import.meta.url).href);

export const photoMethods = {
  _loadFrames(images) {
    images.forEach((img) => {
      // "crop": cut to the animal the local detector found; the full frame otherwise.
      // v: changes when a box is drawn, so the browser doesn't show the crop it kept.
      const version = img.dataset.v ? `?v=${img.dataset.v}` : "";
      if (img.classList.contains("thumb")) {
        img.loading = "lazy"; // a folded section's pictures wait until it is opened
        img.decoding = "async";
      }
      const variant = img.dataset.crop ? "/crop" : img.dataset.small ? "/small" : "";
      const path = `/api/${DOMAIN}/frame/${img.dataset.frame}${variant}${version}`;
      // A frame that won't load shows its fallback picture or is marked broken, and isn't
      // asked for again on every redraw: only after a couple of minutes, since most failures
      // pass (Home Assistant still starting, the photo folder slow to answer).
      const giveUp = () => {
        if (img.dataset.fallback && !img.dataset.fellBack) {
          img.dataset.fellBack = "1";
          img.src = img.dataset.fallback;
        } else if (img.classList.contains("thumb")) {
          // A photo that was never saved (the photo folder was away): say so, not a broken-image icon.
          const gone = document.createElement("div");
          gone.className = "thumb gone";
          gone.setAttribute("role", "img");
          gone.setAttribute("aria-label", "No photo was saved for this sighting");
          gone.textContent = "No photo saved";
          img.replaceWith(gone);
        } else img.classList.add("broken");
      };
      const since = this._broken.get(path);
      if (since && Date.now() - since < 120e3) return giveUp();
      this._broken.delete(path);
      // A failed load is tried twice more, a few seconds apart, each time signed afresh
      // (the link may have expired).
      // (Counted per photo on the card: a redraw replaces the element, and must not start
      // the count again, or a photo that's gone would be asked for on every redraw.)
      img.addEventListener("error", () => {
        if (img.dataset.fellBack) return img.classList.add("broken");
        this._tries = this._tries || new Map();
        const tries = this._tries.get(path) || 0;
        if (tries >= 2) {
          this._tries.delete(path);
          this._broken.set(path, Date.now());
          return giveUp();
        }
        this._tries.set(path, tries + 1);
        delete this._signed[path];
        SIGNED.delete(path);
        keepSigned(); // (an old link that no longer works is not kept)
        setTimeout(() => img.isConnected && this._sign(img, path, giveUp), tries ? 6000 : 2000);
      });
      img.addEventListener("load", () => this._tries?.delete(path));
      this._sign(img, path, giveUp);
    });
  },

  // The photo as it was saved, fetched once someone zooms in, then swapped in place.
  _sharpen(img, view) {
    view.full = true;
    const full = new Image();
    full.addEventListener("load", () => {
      const shown = this.shadowRoot.querySelector(".lbimg");
      if (shown && this._lb === view) shown.src = full.src;
    });
    this._sign(full, `/api/${DOMAIN}/frame/${img.dataset.frame}/full`, () => (view.full = false));
  },

  _sign(img, path, giveUp) {
    // Signed links last a day; sign again in the last hour so a thumbnail never goes stale.
    // Shared by every card on the page (SIGNED), and one request per photo however many
    // redraws ask for it meanwhile.
    useBoot(this._state(this._devices().hub?.keys.to_review)?.attributes?.boot);
    const cached = this._signed[path] || SIGNED.get(path);
    if (cached && cached.exp - Date.now() > 3600e3) {
      this._signed[path] = cached;
      img.src = cached.url;
      return;
    }
    let asking = SIGNING.get(path);
    if (!asking) {
      asking = this._hass
        .callWS({ type: "auth/sign_path", path, expires: 86400 })
        .then((r) => {
          const now = Date.now();
          for (const [p, c] of SIGNED) if (c.exp <= now) SIGNED.delete(p);
          for (const [p, c] of Object.entries(this._signed)) if (c.exp <= now) delete this._signed[p];
          const link = { url: r.path, exp: now + 86400e3 };
          SIGNED.set(path, link);
          keepSigned();
          return link;
        })
        .finally(() => SIGNING.delete(path));
      SIGNING.set(path, asking);
    }
    asking
      .then((link) => {
        this._signed[path] = link;
        if (img.isConnected) img.src = link.url;
      })
      .catch(() => (giveUp ? giveUp() : img.classList.add("broken")));
  },

  // A photo asked for before it is needed (the next one to box): the browser keeps it.
  _preload(sid) {
    this._pre = this._pre || new Map();
    if (this._pre.has(sid)) return;
    const img = new Image();
    this._pre.set(sid, img);
    for (const old of this._pre.keys()) if (this._pre.size > 6) this._pre.delete(old);
    this._sign(img, `/api/${DOMAIN}/frame/${sid}`, () => this._pre.delete(sid));
  },

  _closeLightbox() {
    const from = this._zoom;
    this._zoom = this._lb = this._marked = this._markBox = this._lbType = this._boxFor = null;
    this._marking = this._queue = false;
    this._render(true);
    // Back to the picture it was opened from.
    if (from) this.shadowRoot.querySelector(`[data-zoom="${CSS.escape(from)}"]`)?.focus({ preventScroll: true });
  },

  _lightbox() {
    // The full frame, over everything. Tap the picture to zoom in where you tapped; scroll or
    // pinch to zoom, drag to move around.
    if (!this._zoom) return "";
    const marked = this._marked === this._zoom;
    // The answers stay on the enlarged photo for anything still waiting in To review, and right
    // after a box is drawn (the box is the first half of an answer).
    let ask = "";
    const d = this._devices();
    const sid = String(this._zoom);
    const waiting = this._hidden.has(sid)
      ? undefined
      : (this._state(d.hub?.keys.to_review)?.attributes?.items || []).find((x) => String(x.id) === sid);
    // Opened from Activity: it can be corrected there even when it isn't waiting in To review.
    const it = waiting || (this._hidden.has(sid) ? undefined : this._activityItem(sid));
    const queued = this._queue && this._boxFor === sid;
    if (queued) {
      ask = `<div class="lbask" role="group" aria-label="Box"><button data-lb-cant>Can't box it</button>${
        marked ? `<button data-lb-redo>Redraw</button><button class="lbright" data-lb-next>✓ Next</button>` : ""
      }</div>`;
    } else if (this._boxFor === sid) {
      ask = `<div class="lbask" role="group" aria-label="Box"><button data-lb-skip>Skip the box</button></div>`;
    } else if (this._lbType === sid) {
      ask = `<div class="lbask" role="group" aria-label="What was it?">
          <input data-lb-typed list="nw-lbnames" placeholder="What was it?" aria-label="What was it?">
          <datalist id="nw-lbnames">${this._answers(d).map((n) => `<option value="${esc(n)}">`).join("")}</datalist>
          <button data-lb-typecancel>✕</button><button class="lbright" data-lb-typeok>✓ Save</button>
        </div>`;
    } else if (marked || it) {
      const names = this._answers(d);
      ask = `<div class="lbask" role="group" aria-label="What was it?">
          ${marked ? `<button class="lbundo" data-lb-undo>Remove box</button>` : ""}
          <select data-lb-name aria-label="It was"><option value="">${it ? "It was…" : "What was it?"}</option>${
            names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("")
          }<option value="${TYPE_IT}">Something else (type it)…</option></select>
          ${it ? `<button data-lb-unsure>? Not sure</button>` : ""}
          ${it && it.animal !== "No answer" ? `<button class="lbright" data-lb-right>✓ ${esc(it.animal)}</button>` : ""}
        </div>`;
    }
    return `<div class="lightbox${ask ? " asking" : ""}" role="dialog" aria-modal="true" aria-label="${esc(this._zoomAlt || "Sighting")}">
        <button class="lbclose" title="Close" aria-label="Close">✕</button>
        <button class="lbmark" aria-pressed="${this._marking ? "true" : "false"}" title="Drag a box around what's in the photo: an animal, a person, a car…">Draw a box</button>
        <div class="lbbox" hidden></div>
        <img class="lbimg" data-frame="${esc(this._zoom)}" alt="${esc(this._zoomAlt || "Sighting")}" draggable="false">
        <div class="lbhint" role="status">${
          this._marking
            ? this._boxFor === sid ? `Drag a box around the ${esc(this._boxName)}` : "Drag a box around it"
            : queued
              ? marked ? "Check the box, then ✓" : "Tap to zoom in · Draw a box when ready"
              : marked
              ? "Box saved. What was it?"
              : "Tap to zoom in · scroll, pinch or + and − to zoom · drag or arrows to move"
        }</div>${ask}
      </div>`;
  },

  _wireLightbox() {
    const box = this.shadowRoot.querySelector(".lightbox");
    if (!box) return;
    (box.querySelector("[data-lb-typed]") || box.querySelector(".lbclose")).focus();
    // Tapping around the picture (or ✕) closes it; the picture itself zooms and moves.
    box.addEventListener("click", (ev) => {
      if (ev.target.closest(".lbmark")) {
        // Draw a box: the next drag on the picture draws a box instead of moving it.
        this._marking = !this._marking;
        this._marked = null;
        this._render(true);
        this.shadowRoot.querySelector(".lbmark")?.focus();
        return;
      }
      if (ev.target !== box && !ev.target.closest(".lbclose")) return;
      // A drag that ended beside the picture still ends in a click there: not a close.
      if (ev.target === box && Date.now() - (this._gestureAt || 0) < 500) return;
      this._closeLightbox();
    });
    const outline = box.querySelector(".lbbox");
    let from = null; // where the box being drawn started
    // What was it? Answered right after the box: the same answers as in the list.
    const leave = () => {
      this._zoom = this._lb = this._marked = this._markBox = this._lbType = this._boxFor = null;
      this._marking = this._queue = false;
    };
    box.querySelector("[data-lb-cant]")?.addEventListener("click", () => this._nextNeed({ skip: true }));
    box.querySelector("[data-lb-redo]")?.addEventListener("click", () => {
      this._marked = this._markBox = null;
      this._marking = true;
      this._render(true);
    });
    box.querySelector("[data-lb-next]")?.addEventListener("click", () => this._nextNeed({ box: this._markBox }));
    box.querySelector("[data-lb-skip]")?.addEventListener("click", () => this._closeLightbox());
    const typed = box.querySelector("[data-lb-typed]");
    const saveTyped = () => {
      const sid = String(this._zoom);
      const value = typed.value.trim();
      if (!value) return typed.focus();
      leave();
      this._answer(sid, value);
    };
    box.querySelector("[data-lb-typeok]")?.addEventListener("click", saveTyped);
    typed?.addEventListener("keydown", (ev) => ev.key === "Enter" && saveTyped());
    if (typed) typed.value = this._lbText || ""; // kept across a redraw
    typed?.addEventListener("input", () => (this._lbText = typed.value));
    box.querySelector("[data-lb-typecancel]")?.addEventListener("click", () => {
      this._lbType = null;
      this._render(true);
    });
    box.querySelector("[data-lb-right]")?.addEventListener("click", () => {
      const sid = String(this._zoom);
      leave();
      this._answer(sid, "right");
    });
    box.querySelector("[data-lb-unsure]")?.addEventListener("click", () => {
      const sid = String(this._zoom);
      leave();
      this._answer(sid, "unsure");
    });
    box.querySelector("[data-lb-name]")?.addEventListener("change", (ev) => {
      const sid = String(this._zoom);
      const value = ev.target.value;
      if (!value) return;
      const listed = (this._state(this._devices().hub?.keys.to_review)?.attributes?.items || []).some((x) => String(x.id) === sid);
      if (value === TYPE_IT && !listed) {
        this._lbType = sid; // not in To review: typed here, on the picture
        this._lbText = "";
        this._render(true);
        return;
      }
      leave();
      if (value === TYPE_IT) {
        // Not on the list: type it in the row of the list.
        this._typing = sid;
        this._typedText = "";
        this._typedMsg = "";
        this._render(true);
        if (!this.shadowRoot.querySelector("input[data-type-sid]")) {
          // Its row isn't among the first few: show them all.
          this._all = true;
          this._render(true);
        }
        this.shadowRoot.querySelector("input[data-type-sid]")?.focus();
        return;
      }
      this._answer(sid, value);
    });
    box.querySelector("[data-lb-undo]")?.addEventListener("click", () => {
      const sid = this._zoom;
      this._marked = this._markBox = null;
      Promise.resolve(this._hass.callService(DOMAIN, "mark_animal", { sighting_id: sid }))
        .catch((err) => alert(`Mark not undone: ${err.message || err}`))
        .finally(() => this._zoom === sid && this._render(true));
    });
    const img = box.querySelector(".lbimg");
    // A listed photo's small picture is already on the page: it shows at once, drawing can
    // begin, and the larger one replaces it when it arrives.
    if (this._queue) {
      const small = this.shadowRoot.querySelector(`img[data-small][data-frame="${CSS.escape(String(this._zoom))}"]`);
      if (small?.complete && small.naturalWidth && !img.src) img.src = small.src;
    }
    // Kept on the card, so a redraw while it's open (a new sighting) keeps the zoom.
    const v = (this._lb = this._lb || { s: 1, x: 0, y: 0 });
    // The box that was just saved, shown over the picture (only while it isn't zoomed).
    const placeSaved = () => {
      if (from) return;
      const saved = this._marked === this._zoom ? this._markBox : null;
      const r = img.getBoundingClientRect();
      if (!saved || !r.width) {
        outline.hidden = true;
        return;
      }
      const lb = box.getBoundingClientRect();
      Object.assign(outline.style, {
        left: `${r.left - lb.left + saved[0] * r.width}px`, top: `${r.top - lb.top + saved[1] * r.height}px`,
        width: `${(saved[2] - saved[0]) * r.width}px`, height: `${(saved[3] - saved[1]) * r.height}px`,
      });
      outline.hidden = false;
    };
    const apply = () => {
      if (v.s <= 1) Object.assign(v, { s: 1, x: 0, y: 0 });
      // Never further than the picture's own edge. (Not before it has a size: after a redraw
      // that would throw away where you had moved to.)
      if (img.offsetWidth) {
        const mx = (img.offsetWidth * (v.s - 1)) / 2;
        const my = (img.offsetHeight * (v.s - 1)) / 2;
        v.x = Math.max(-mx, Math.min(mx, v.x));
        v.y = Math.max(-my, Math.min(my, v.y));
      }
      img.style.transform = `translate(${v.x}px, ${v.y}px) scale(${v.s})`;
      if (v.s > 1.5 && !v.full) this._sharpen(img, v);
      img.style.cursor = v.s > 1 ? "grab" : "zoom-in";
      placeSaved();
    };
    const zoomAt = (px, py, scale) => {
      const next = Math.max(1, Math.min(8, scale));
      const r = img.getBoundingClientRect();
      v.x += (px - (r.left + r.width / 2)) * (1 - next / v.s);
      v.y += (py - (r.top + r.height / 2)) * (1 - next / v.s);
      v.s = next;
      apply();
    };
    img.addEventListener("load", apply);
    apply();
    box.addEventListener(
      "wheel",
      (ev) => {
        ev.preventDefault();
        zoomAt(ev.clientX, ev.clientY, v.s * Math.exp(-ev.deltaY * 0.0015));
      },
      { passive: false }
    );
    const down = new Map();
    let moved = false;
    let pinch = 0;
    let mid = null;
    const pair = () => {
      const [p, q] = [...down.values()];
      return { dist: Math.hypot(p.x - q.x, p.y - q.y), x: (p.x + q.x) / 2, y: (p.y + q.y) / 2 };
    };
    const drawBox = (ev) => {
      // Relative to the lightbox: it may not start at the page's corner (a card inside a
      // container shifts it), and its pointer coordinates are the page's.
      const lb = box.getBoundingClientRect();
      const l = Math.min(from.x, ev.clientX) - lb.left, t = Math.min(from.y, ev.clientY) - lb.top;
      Object.assign(outline.style, {
        left: `${l}px`, top: `${t}px`, width: `${Math.abs(ev.clientX - from.x)}px`, height: `${Math.abs(ev.clientY - from.y)}px`,
      });
      outline.hidden = false;
    };
    // iPhones can still scroll the page under a finger that is drawing (touch-action isn't
    // always honoured there): a touch that moves on the photo never scrolls anything.
    img.addEventListener("touchmove", (ev) => ev.preventDefault(), { passive: false });
    img.addEventListener("pointerdown", (ev) => {
      try {
        img.setPointerCapture(ev.pointerId);
      } catch {
        // already gone (a very quick tap): it still counts
      }
      down.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
      if (down.size === 2) {
        // A second finger: zoom and move, even while drawing (a box begun is dropped).
        from = null;
        outline.hidden = true;
        moved = true;
        const p = pair();
        pinch = p.dist;
        mid = { x: p.x, y: p.y };
        return;
      }
      if (this._marking) {
        from = { x: ev.clientX, y: ev.clientY, id: ev.pointerId };
        return;
      }
      if (down.size === 1) moved = false;
    });
    img.addEventListener("pointermove", (ev) => {
      if (from && ev.pointerId === from.id) return drawBox(ev);
      const was = down.get(ev.pointerId);
      if (!was) return;
      const now = { x: ev.clientX, y: ev.clientY };
      down.set(ev.pointerId, now);
      if (down.size === 2) {
        const p = pair();
        if (pinch && mid) {
          v.x += p.x - mid.x;
          v.y += p.y - mid.y;
          zoomAt(p.x, p.y, (v.s * p.dist) / pinch);
        }
        pinch = p.dist;
        mid = { x: p.x, y: p.y };
        moved = true;
        return;
      }
      if (this._marking) return; // one finger is drawing (above), or has nothing to do
      if (Math.abs(now.x - was.x) + Math.abs(now.y - was.y) > 0) {
        if (Math.hypot(now.x - was.x, now.y - was.y) > 3) moved = true;
        v.x += now.x - was.x;
        v.y += now.y - was.y;
        apply();
      }
    });
    const up = (ev) => {
      const had = down.delete(ev.pointerId);
      if (from && ev.pointerId === from.id) {
        this._gestureAt = Date.now();
        // The box, as fractions of the picture as it is shown (zoomed or not).
        const r = img.getBoundingClientRect();
        const f = (v, start, size) => Math.max(0, Math.min(1, (v - start) / size));
        const b = [
          f(Math.min(from.x, ev.clientX), r.left, r.width), f(Math.min(from.y, ev.clientY), r.top, r.height),
          f(Math.max(from.x, ev.clientX), r.left, r.width), f(Math.max(from.y, ev.clientY), r.top, r.height),
        ];
        from = null;
        outline.hidden = true;
        // A slip, not a box (or the picture isn't showing yet): nothing is saved.
        if (ev.type === "pointercancel" || !r.width || !r.height || !(b[2] - b[0] >= 0.01) || !(b[3] - b[1] >= 0.01)) return;
        const sid = this._zoom;
        this._marking = false;
        const saved = b.map((v) => Math.round(v * 10000) / 10000);
        if (this._queue) {
          // A listed photo: shown on the picture to check, saved by ✓.
          this._marked = sid;
          this._markBox = saved;
          this._render(true);
          return;
        }
        // Shown at once (the save to the photo folder can take a second or two): the box stays
        // on the picture and it asks what it was; a failure takes it back.
        this._boxed.add(String(sid));
        if (this._boxFor === sid) this._closeLightbox(); // asked for after the answer: done
        else {
          this._marked = sid;
          this._markBox = saved;
          this._render(true);
        }
        Promise.resolve(this._hass.callService(DOMAIN, "mark_animal", { sighting_id: sid, box: saved })).then(() => {
          this._actStamp = null; // its small picture changed
          this._render();
        }).catch((err) => {
          if (this._marked === sid) this._marked = this._markBox = null;
          alert(`Box not saved: ${err.message || err}`);
          if (this._zoom === sid) this._render(true);
        });
        return;
      }
      if (!had) return;
      if (moved) this._gestureAt = Date.now();
      pinch = 0;
      mid = null;
      if (down.size || moved || ev.type === "pointercancel") return;
      if (this._marking) return; // a tap while drawing is nothing
      // A tap: zoom in where it landed, or back out.
      if (v.s > 1) {
        v.s = 1;
        apply();
      } else zoomAt(ev.clientX, ev.clientY, 3);
    };
    img.addEventListener("pointerup", up);
    img.addEventListener("pointercancel", up);
    // Keyboard: + and - zoom, the arrows move, Tab stays on Close (nothing behind it is reachable).
    box.addEventListener("keydown", (ev) => {
      if (ev.target.matches?.("select, input") && ev.key !== "Tab") return; // the list and the box keep their own keys
      const r = img.getBoundingClientRect();
      const mid = [r.left + r.width / 2, r.top + r.height / 2];
      const move = { ArrowLeft: [60, 0], ArrowRight: [-60, 0], ArrowUp: [0, 60], ArrowDown: [0, -60] }[ev.key];
      if (ev.key === "Tab") {
        // Tab goes between the two buttons (nothing behind the picture is reachable).
        const buttons = [...box.querySelectorAll("button, select, input")];
        buttons[(buttons.indexOf(this.shadowRoot.activeElement) + 1) % buttons.length].focus();
      }
      else if (ev.key === "+" || ev.key === "=") zoomAt(mid[0], mid[1], v.s * 1.5);
      else if (ev.key === "-" || ev.key === "_") zoomAt(mid[0], mid[1], v.s / 1.5);
      else if (move && v.s > 1) {
        v.x += move[0];
        v.y += move[1];
        apply();
      } else return;
      ev.preventDefault();
    });
  },
};
