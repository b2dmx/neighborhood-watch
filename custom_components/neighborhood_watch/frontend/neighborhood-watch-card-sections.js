// The other sections: animals, wildlife, activity, summaries, switches and scans.
// Methods of the card (added to it in neighborhood-watch-card.js).
// Fetched with this file's version, so an update always brings all of the card's files.
const VERSION = new URL(import.meta.url).search;
const { DOMAIN, esc, ago, clock, seenText, ACT_PAGE, dayName } = await import(new URL("./neighborhood-watch-card-shared.js" + VERSION, import.meta.url).href);
const { NWSprites } = await import(new URL("./neighborhood-watch-sprites.js" + VERSION, import.meta.url).href);

export const sectionMethods = {
  // The list is asked for when something it shows may have changed: a check or an answer.
  _loadActivity(d) {
    const stamp = [d.hub?.keys.to_review, ...d.cameras.map((c) => c.keys.last_detection)]
      .map((id) => this._state(id)?.last_updated)
      .join("|");
    if (stamp === this._actStamp) return;
    this._actStamp = stamp;
    const asked = (this._actAsked = (this._actAsked || 0) + 1);
    Promise.resolve(this._hass.callWS({ type: `${DOMAIN}/activity` }))
      .then((r) => ({ visits: r?.visits || [] }))
      .catch((err) => ({ visits: this._activity?.visits || [], error: err.message || String(err) }))
      .then((got) => {
        if (asked !== this._actAsked) return; // a newer question is under way
        this._activity = got;
        this._render();
      });
  },

  _activityItem(sid) {
    for (const v of this._activity?.visits || []) {
      const found = v.photos.find((p) => String(p.id) === String(sid));
      if (found) return found;
    }
    return undefined;
  },

  _activityList(d) {
    this._loadActivity(d);
    const got = this._activity;
    const head = `<div class="section"><h2>Activity · last 7 days</h2>`;
    if (!got) return `${head}<div class="muted">Loading…</div></div>`;
    const failed = got.error ? `<div class="muted" role="alert">Couldn't load: ${esc(got.error)}</div>` : "";
    if (!got.visits.length) return `${head}${failed || `<div class="muted">Nothing seen in the last 7 days.</div>`}</div>`;
    const shown = got.visits.slice(0, this._actShown || ACT_PAGE);
    let day = "";
    const rows = shown.map((v) => {
      const name = dayName(v.end); // the order of the list, so a day is headed once
      const title = name === day ? "" : `<h3 class="actday">${esc((day = name))}</h3>`;
      const mins = Math.round((new Date(v.end) - new Date(v.start)) / 60e3);
      const long = v.checks < 2 ? "seen once" : `about ${mins < 1 ? "a minute" : `${mins} min`}, ${v.checks} checks`;
      const when = mins < 1 ? clock(v.start) : `${clock(v.start)} – ${clock(v.end)}`;
      const pics = v.photos
        .map((p) => `<img class="thumb" data-frame="${esc(p.id)}" data-crop="1"${p.v ? ` data-v="${esc(p.v)}"` : ""} data-zoom="${esc(p.id)}" alt="${esc(v.animal)} at ${esc(v.where)}, ${esc(clock(p.time))}" title="Tap to enlarge or correct">`)
        .join("");
      return `${title}<div class="act">
          <div class="actinfo"><b>${esc(v.animal)}</b> <span class="muted">· ${esc(v.where)}</span>
            <div class="muted small">${esc(when)} · ${esc(long)} · ${v.status === "reviewed" ? "✓ " : ""}${esc(v.status)}</div></div>
          <div class="actpics">${pics || `<span class="muted small">No photo saved</span>`}</div>
        </div>`;
    });
    const more = got.visits.length > shown.length
      ? `<div class="muted">${got.visits.length - shown.length} earlier. <button class="chip" data-actmore>Show more</button></div>`
      : "";
    return `${head}${failed}${rows.join("")}${more}</div>`;
  },

  _scan(hub) {
    const s = this._state(hub.keys.last_scan);
    const a = s?.attributes || {};
    let status = `<span class="muted">No scans yet.</span>`;
    if (s && !["unknown", "unavailable"].includes(s.state)) {
      const tally = Object.entries(a.tally || {})
        .sort((x, y) => y[1] - x[1])
        .map(([k, n]) => `${n} ${esc(k)}`)
        .join(", ");
      status = `<b>${esc(a.folder || "")}</b> · ${esc(s.state)}${tally ? ` · ${tally}` : ""}${
        a.report ? `<div class="muted">Report: ${esc(a.report)}/index.html</div>` : ""
      }${a.error ? `<div class="muted">${esc(a.error)}</div>` : ""}`;
    }
    return `<div class="section"><h2>Scan a folder</h2>
      <div class="status">${status}</div>
      <div class="acts"><input data-folder placeholder="Folder in the detector's scan folder, e.g. trailcam" value="${esc(this._scanFolder || "")}">
      <button class="chip" data-scan>Scan</button></div></div>`;
  },

  _toggles(k) {
    // Icon toggles for an animal's Alerts, Critical alerts and Missing mode switches.
    // The name says what it is; aria-pressed says whether it's on.
    const t = (id, icon, offIcon, label, name, alarm) => {
      const s = id && this._state(id);
      if (!s) return "";
      const isOn = s.state === "on";
      return `<button class="tog ${isOn ? (alarm ? "alarm" : "on") : ""}" data-toggle="${esc(id)}" title="${name}" aria-label="${name}" aria-pressed="${isOn}">
          <ha-icon icon="${isOn ? icon : offIcon}"></ha-icon><span>${label}</span></button>`;
    };
    return (
      t(k.alerts, "mdi:bell", "mdi:bell-off-outline", "Alerts", "Alerts") +
      t(k.critical_alerts, "mdi:bell-ring", "mdi:bell-ring-outline", "Critical", "Critical alerts", true) +
      t(k.missing_mode, "mdi:map-marker-alert", "mdi:map-marker-question-outline", "Missing", "Missing mode", true)
    );
  },

  _checkInfrared() {
    // A collar shows grey when the animal's latest photo is night vision (no colour to go by).
    this._ir = this._ir || {};
    for (const a of this._devices().animals || []) {
      const seen = this._state(a.keys.last_seen);
      const photo = this._state(a.keys.last_photo);
      const url = photo?.attributes?.entity_picture;
      const look = seen?.attributes?.appearance;
      // One answer per photo: the link's access token changes every few minutes, the photo
      // (the image entity's state) only when a new one is taken.
      const was = this._ir[a.keys.last_photo];
      if (!look || !NWSprites.hasCollar(look) || !url || was?.photo === photo.state) continue;
      const mine = (this._ir[a.keys.last_photo] = { photo: photo.state, ir: false });
      NWSprites.isInfrared(url, `${a.keys.last_photo}|${photo.state}`).then((ir) => {
        mine.ir = ir;
        if (ir && this._ir[a.keys.last_photo] === mine) this._render(true);
      });
    }
  },

  _more(entityId) {
    this.dispatchEvent(new CustomEvent("hass-more-info", { detail: { entityId }, bubbles: true, composed: true }));
  },

  _animals(animals, hub) {
    // The main row holds the animals you track closely; the rest (picked in the card's settings)
    // and unknown animals the AI couldn't name sit under "Also seen".
    const others = new Set(this._config.others || []);
    const main = animals.filter((a) => !others.has(a.id)).map((a) => this._tile(a));
    const unknown = Object.entries(this._state(hub?.keys.wildlife)?.attributes?.unknown || {}).map(([n, k]) => this._unknownTile(n, k, hub));
    const also = [...animals.filter((a) => others.has(a.id)).map((a) => this._tile(a)), ...unknown];
    return `<div class="section">${main.length ? `<div class="grid">${main.join("")}</div>` : ""}${
      also.length ? `<div class="subhead">Also seen</div><div class="grid">${also.join("")}</div>` : ""
    }</div>`;
  },

  // An unknown animal ("Unknown Cat"): drawn as the nearest ready-made look to the coat the
  // AI described at its latest sighting.
  _unknownTile(name, k, hub) {
    const live = k.last_seen && Date.now() - new Date(k.last_seen).getTime() < 10 * 60e3;
    // Always a sprite: its own kind's when there is one (an unknown fox), else the cat
    // look nearest to the coat the AI described.
    const kind = /cat/i.test(name) ? null : NWSprites.spriteKind(name.replace(/^unknown\s+/i, ""));
    const spec = kind ? { wild: kind } : { cat: NWSprites.nearestLook(k) };
    const pic = `<canvas class="sprite" width="48" height="48" data-sprite="${esc(JSON.stringify({ ...spec, ...(live ? { mode: "alert" } : {}) }))}" role="img" aria-label="${esc(name)}"></canvas>`;
    const badges = [];
    if (k.tonight) badges.push(`<span class="badge">${esc(k.tonight)} tonight</span>`);
    if (k.possible) badges.push(`<span class="badge dim">possible</span>`);
    const status = live
      ? `<span class="live">● On camera · ${esc(k.where || "")}</span>`
      : `${esc(k.where || "")} · <span data-ago="${esc(k.last_seen || "")}">${ago(k.last_seen)}</span>`;
    return `<div class="tile ${live ? "is-live" : ""}" title="${esc(k.description || "")}">
        <div class="pic" data-more="${esc(hub.keys.wildlife)}"><div class="nophoto">${pic}</div>
          <div class="over"><div class="name">${esc(name)}</div><div class="status">${status}</div></div>
          <div class="badges">${badges.join("")}</div>
        </div>
      </div>`;
  },

  _tile(a) {
    {
      const k = a.keys;
      const photo = this._state(k.last_photo);
      const onCam = this._state(k.on_camera);
      const seen = this._state(k.last_seen);
      const where = this._state(k.location);
      const tonight = this._state(k.sightings_tonight);
      const missing = this._state(k.missing_mode);
      const absent = this._state(k.recently_absent);
      const live = onCam?.state === "on";
      let status;
      if (live) status = `<span class="live">● On camera · ${esc(onCam.attributes.camera || "")}</span>`;
      else if (seen && !["unknown", "unavailable"].includes(seen.state))
        status = `${esc(where?.state)} · <span data-ago="${esc(seen.state)}">${ago(seen.state)}</span>`;
      else status = `Not seen yet`;
      // A sighting photo shows for photo_hours, then the tile goes back to the drawn face.
      const hours = Number(this._config.photo_hours ?? 12);
      const fresh = !hours || Date.now() - new Date(photo?.state).getTime() < hours * 3600e3;
      const hasPhoto =
        photo && !["unknown", "unavailable"].includes(photo.state) && photo.attributes.entity_picture && fresh;
      // The photo's crop around the animal: smaller and quicker than the whole frame, which
      // stays the fallback (an older photo, or no training data saved).
      const cropId = seen?.attributes?.photo_id;
      // Its own look when one is set, else the ready-made look nearest to its description.
      const attrs = seen?.attributes || {};
      const look = attrs.appearance || NWSprites.nearestLook({ pattern: attrs.pattern, base: attrs.base, description: attrs.looks || "" });
      const ir = NWSprites.hasCollar(look) && this._ir?.[a.keys.last_photo]?.ir;
      // Away lately: asleep for part of the time, more the longer it has been gone.
      const awayDays = !live && absent?.state === "on" && seen ? (Date.now() - new Date(seen.state).getTime()) / 864e5 : NaN;
      const mode = live ? { mode: "alert" } : awayDays >= 0 ? { mode: "sleep", share: NWSprites.sleepShare(awayDays) } : {};
      const sprite = { cat: { ...look, ...(ir ? { ir: true } : {}) }, ...mode };
      // No real photo (never seen, or it's older than the card keeps): the animal's sprite.
      const img = !hasPhoto
        ? `<div class="nophoto"><canvas class="sprite" width="48" height="48" data-sprite="${esc(JSON.stringify(sprite))}" role="img" aria-label="${esc(a.name)}"></canvas></div>`
        : cropId
          ? `<img data-frame="${esc(cropId)}" data-crop="1"${attrs.photo_v ? ` data-v="${esc(attrs.photo_v)}"` : ""} data-fallback="${esc(photo.attributes.entity_picture)}" alt="${esc(a.name)}">`
          : `<img src="${esc(photo.attributes.entity_picture)}" alt="${esc(a.name)}">`;
      const badges = [];
      const neverSeen = !seen || ["unknown", "unavailable"].includes(seen.state);
      if (tonight && Number(tonight.state) > 0) badges.push(`<span class="badge">${esc(tonight.state)} tonight</span>`);
      if (absent?.state === "on" && !neverSeen) badges.push(`<span class="badge dim">away lately</span>`);
      if (missing?.state === "on") badges.push(`<span class="badge alarm">MISSING</span>`);
      return `<div class="tile ${live ? "is-live" : ""} ${missing?.state === "on" ? "is-missing" : ""}">
          <div class="pic" data-more="${esc(hasPhoto ? k.last_photo : k.last_seen || "")}">${img}
            <div class="over"><div class="name">${esc(a.name)}</div><div class="status">${status}</div></div>
            <div class="badges">${badges.join("")}</div>
          </div>
          <div class="toggles">${this._toggles(k)}</div>
        </div>`;
    }
  },

  _wildlife(hub) {
    // Wildlife kinds live on the hub's Wildlife sensor: no device per animal.
    const rows = [];
    const seen = this._state(hub.keys.wildlife)?.attributes?.kinds || {};
    for (const [name, k] of Object.entries(seen)) {
      const tag = k.pest ? ` <span class="badge alarm">pest</span>` : "";
      const maybe = k.possible ? ` <span class="muted">(possible)</span>` : "";
      const kind = NWSprites.spriteKind(name);
      const fresh = k.last_seen && Date.now() - new Date(k.last_seen).getTime() < 15 * 60e3;
      const pic = kind
        ? `<canvas class="wsprite" width="48" height="48" data-sprite="${esc(JSON.stringify({ wild: kind, ...(fresh ? { mode: "walk" } : {}) }))}" aria-hidden="true"></canvas>`
        : "";
      rows.push(`<div class="row" data-more="${esc(hub.keys.wildlife)}">
          <span class="rname">${pic}${esc(name)}${tag}${maybe}</span>
          <span class="rinfo">${esc(k.where || "")} · <span data-ago="${esc(k.last_seen || "")}">${ago(k.last_seen)}</span></span>
          <span class="rcount">${k.tonight ? `${esc(k.tonight)} tonight` : ""}</span>
        </div>`);
    }
    if (!rows.length) return "";
    return `<div class="section"><h2>Wildlife</h2>${rows.join("")}</div>`;
  },

  _summary(hub) {
    const s = this._state(hub.keys.night_summary);
    const lines = s?.attributes?.lines || [];
    // A fresh install has no summary yet: say when the first one comes.
    const first = s?.attributes?.built_at ? "" : " The first summary arrives in the morning.";
    const body = lines.length ? lines.map((l) => `<div>${esc(l)}</div>`).join("") : `<div class="muted">No sightings last night.${first}</div>`;
    return `<div class="section"><h2>Last night</h2>${body}</div>`;
  },

  _recent(cameras) {
    const rows = cameras
      .map((c) => ({ c, s: this._state(c.keys.last_detection) }))
      .filter(({ s }) => s && !["unknown", "unavailable"].includes(s.state))
      .sort((a, b) => String(b.s.attributes.time || "").localeCompare(String(a.s.attributes.time || "")))
      .map(({ c, s }) => {
        const a = s.attributes;
        const sid = a.id;
        const nothing = (a.animal || "") === "Nothing" || !a.animal;
        const off = this._answered.has(String(sid)) ? " disabled" : "";
        const buttons =
          sid && !nothing
            ? `<button class="mini" data-answer="unsure" data-sid="${esc(sid)}" title="Not sure" aria-label="Not sure"${off}>?</button><button class="mini" data-answer="right" data-sid="${esc(sid)}" title="Right" aria-label="Right"${off}>✓</button>`
            : "";
        return `<div class="row"><span class="rname" data-more="${esc(c.keys.last_frame || "")}">${esc(c.name)}</span><span class="rinfo">${esc(s.state)}${seenText(a)}</span><span class="rcount">${clock(a.time)}</span>${buttons}</div>`;
      });
    return `<div class="section"><h2>Recent detections</h2>${rows.join("") || `<div class="muted">Nothing yet — checks run when a camera sees motion.</div>`}</div>`;
  },

  _switches(d) {
    const chips = d.cameras
      .filter((c) => c.keys.critical_alerts)
      .map((c) => {
        const s = this._state(c.keys.critical_alerts);
        return `<button class="chip ${s?.state === "on" ? "alarm" : ""}" data-toggle="${esc(c.keys.critical_alerts)}" aria-pressed="${s?.state === "on"}">${esc(c.name)}</button>`;
      });
    const hub = d.hub?.keys || {};
    for (const [key, label] of [["pest_critical", "Pests"], ["other_critical", "Other wildlife"], ["unknown_critical", "Unknown animals"], ["motion_critical", "Unsure motion"]]) {
      const s = hub[key] && this._state(hub[key]);
      if (s) chips.push(`<button class="chip ${s.state === "on" ? "alarm" : ""}" data-toggle="${esc(hub[key])}" aria-pressed="${s.state === "on"}">${label}</button>`);
    }
    if (!chips.length) return "";
    return `<div class="section"><h2>Critical alerts</h2><div class="muted small">On = alerts ring even in silent mode.</div><div class="chips">${chips.join("")}</div></div>`;
  },
};
