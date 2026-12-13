// The Alerts tab of Home Assistant's sidebar page, on this page: the same view
// (neighborhood-watch-alerts.js is a copy of the integration's file), talking to Home
// Assistant through the page's own link. Nothing about alerts is kept here.
import { AlertsView } from "./neighborhood-watch-alerts.js";

// The sidebar page's base rules the view is drawn with, in this page's colours.
const BASE = `
  :host {
    display: block; color: var(--text); font-family: inherit;
    --primary-background-color: var(--surface); --card-background-color: var(--bg);
    --primary-text-color: var(--text); --secondary-text-color: var(--muted);
    --primary-color: var(--accent); --text-primary-color: var(--accent-text);
    --divider-color: var(--line); --error-color: var(--bad); --secondary-background-color: var(--chip);
    --nw-line: var(--line); --nw-accent: var(--accent); --nw-on-accent: var(--accent-text);
    --nw-good: var(--good); --nw-warn: var(--warn); --nw-bad: var(--bad); --nw-chip: var(--chip);
  }
  * { box-sizing: border-box; }
  header {
    position: sticky; top: 0; z-index: 2;
    background: var(--app-header-background-color); color: var(--app-header-text-color, var(--primary-text-color));
    border-bottom: var(--app-header-border-bottom, 1px solid var(--nw-line));
  }
  .toolbar { display: flex; align-items: center; gap: 4px; height: var(--header-height, 56px); padding: 0 12px; font-size: 20px; }
  .toolbar .title { flex: 1; margin-left: 12px; }
  .tabs { position: relative; display: flex; gap: 4px; padding: 0 12px; overflow-x: auto; scrollbar-width: none; }
  /* More tabs off the right edge (phones): fade it out. */
  .tabs.more {
    -webkit-mask-image: linear-gradient(to right, #000 calc(100% - 32px), transparent);
    mask-image: linear-gradient(to right, #000 calc(100% - 32px), transparent);
  }
  .tabs::-webkit-scrollbar { display: none; }
  .tab {
    font: inherit; font-size: 14px; font-weight: 500; color: inherit; opacity: .75; background: none; border: 0;
    padding: 10px 14px 12px; cursor: pointer; white-space: nowrap; border-bottom: 3px solid transparent;
  }
  .tab[aria-selected=true] { opacity: 1; border-bottom-color: currentColor; }
  .icon-btn {
    width: 40px; height: 40px; border: 0; border-radius: 50%; background: none; color: inherit;
    display: grid; place-items: center; cursor: pointer; flex: none;
  }
  .icon-btn svg { width: 24px; height: 24px; fill: currentColor; }
  [hidden] { display: none !important; }
  main { max-width: 960px; margin: 0 auto; padding: 16px 16px 64px; }
  .intro { color: var(--secondary-text-color); font-size: 14px; margin: 4px 4px 16px; max-width: 70ch; }
  .card {
    background: var(--card-background-color); border: 1px solid var(--nw-line);
    border-radius: var(--ha-card-border-radius, 12px); padding: 16px 20px; margin-bottom: 16px;
  }
  .card.flush { padding: 0; overflow: hidden; }
  h2 { font-size: 18px; font-weight: 500; margin: 0 0 4px; }
  h3 { font-size: 15px; font-weight: 500; margin: 0 0 12px; }
  .card > .hint + .row { margin-top: 14px; }
  .card > h4 { font-size: 13px; font-weight: 500; color: var(--secondary-text-color); margin: 20px 0 10px; }
  .desc { color: var(--secondary-text-color); font-size: 14px; margin-bottom: 12px; }
  .desc ha-markdown { --markdown-paragraph-margin: 0; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px 20px; }
  .label { color: var(--secondary-text-color); font-size: 13px; }
  .value { font-weight: 500; overflow-wrap: anywhere; }
  .head { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
  .head h3 { margin: 0; flex: 1; }
  .chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 99px;
    background: var(--nw-chip); font-size: 13px; font-weight: 500; white-space: nowrap;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--secondary-text-color); }
  .dot.good { background: var(--nw-good); } .dot.warn { background: var(--nw-warn); } .dot.bad { background: var(--nw-bad); }
  .row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .row + .row { margin-top: 14px; }
  .row > .label { min-width: 190px; font-size: 14px; color: var(--primary-text-color); }
  .group { display: inline-flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  @media (max-width: 520px) {
    .row > .label { min-width: 0; flex: 1 0 100%; }
    .row.inline > .label { flex: 1 1 auto; }
  }
  .hint { color: var(--secondary-text-color); font-size: 13px; margin-top: 8px; }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .actions.end { justify-content: flex-end; margin-top: 16px; }
  .saved { color: var(--nw-good); font-size: 14px; margin-right: auto; }
  button.btn, a.btn {
    font: inherit; font-size: 14px; font-weight: 500; border: 0; border-radius: 99px; padding: 8px 18px;
    background: var(--nw-accent); color: var(--nw-on-accent); cursor: pointer; text-decoration: none;
    display: inline-flex; align-items: center; gap: 6px;
  }
  .btn.quiet { background: none; color: var(--nw-accent); border: 1px solid var(--nw-line); }
  .btn.danger { background: none; color: var(--nw-bad); border: 1px solid var(--nw-line); }
  button:disabled { opacity: .45; cursor: default; }
  button:focus-visible, a:focus-visible, select:focus-visible, input:focus-visible, .seg label:has(input:focus-visible) {
    outline: 2px solid var(--nw-accent); outline-offset: 2px;
  }
  header button:focus-visible { outline: 2px solid currentColor; outline-offset: -3px; }
  .item:focus-visible { outline-offset: -2px; }
  h2[tabindex="-1"]:focus { outline: none; }
  select, input[type=number] {
    font: inherit; font-size: 14px; color: var(--primary-text-color); background: var(--card-background-color);
    border: 1px solid var(--nw-line); border-radius: 10px; padding: 6px 10px;
  }
  select option { background-color: var(--primary-background-color, #111); color: var(--primary-text-color); }
  input[type=number] { width: 90px; }
  .seg { display: inline-flex; border: 1px solid var(--nw-line); border-radius: 99px; overflow: hidden; }
  .seg label { padding: 6px 16px; cursor: pointer; font-size: 14px; font-weight: 500; }
  .seg label + label { border-left: 1px solid var(--nw-line); }
  .seg input { position: absolute; opacity: 0; pointer-events: none; }
  .seg label:has(input:checked) { background: var(--nw-accent); color: var(--nw-on-accent); }
  .seg.days { max-width: 100%; }
  .seg.days label { padding: 6px 10px; flex: 1 1 0; text-align: center; min-width: 0; }
  .switch { position: relative; width: 44px; height: 26px; flex: none; }
  .switch input { opacity: 0; width: 100%; height: 100%; margin: 0; position: absolute; cursor: pointer; z-index: 1; }
  .switch span {
    position: absolute; inset: 0; border-radius: 99px; transition: background .15s;
    /* Off: the track at half strength (the knob stays solid). */
    background: color-mix(in srgb, var(--switch-unchecked-track-color, var(--secondary-text-color)) 50%, transparent);
  }
  .switch span::after {
    content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%;
    background: var(--switch-unchecked-button-color, var(--primary-background-color)); transition: transform .15s;
  }
  .switch input:checked + span { background: var(--nw-accent); }
  .switch input:checked + span::after { transform: translateX(18px); background: var(--switch-checked-button-color, var(--nw-on-accent)); }
  .switch input:focus-visible + span { outline: 2px solid var(--nw-accent); outline-offset: 2px; }
  .switch input:disabled + span { opacity: .45; }
  .bar { height: 6px; border-radius: 99px; background: var(--nw-chip); overflow: hidden; margin-top: 10px; }
  .bar div { height: 100%; background: var(--nw-accent); transition: width .4s; }
  .table-wrap { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--nw-line); white-space: nowrap; }
  th { color: var(--secondary-text-color); font-weight: 500; font-size: 13px; }
  tr:last-child td { border-bottom: 0; }
  .better { color: var(--nw-good); } .worse { color: var(--nw-bad); }
  .muted { color: var(--secondary-text-color); }
  .error { color: var(--nw-bad); margin-top: 8px; font-size: 14px; }
  .list { list-style: none; margin: 0; padding: 0; }
  .list li + li { border-top: 1px solid var(--nw-line); }
  .item {
    display: flex; align-items: center; gap: 14px; width: 100%; padding: 12px 16px; border: 0; background: none;
    font: inherit; color: inherit; text-align: left; cursor: pointer; min-height: 64px;
  }
  .item:hover { background: var(--nw-chip); }
  .item .name { font-weight: 500; }
  .item .sub { color: var(--secondary-text-color); font-size: 13px; }
  .item .text { flex: 1; min-width: 0; }
  .item svg.chev { width: 20px; height: 20px; fill: var(--secondary-text-color); flex: none; }
  .avatar {
    width: 44px; height: 44px; border-radius: 12px; background: var(--nw-chip); flex: none;
    display: grid; place-items: center; font-weight: 600; color: var(--secondary-text-color); overflow: hidden;
  }
  .avatar neighborhood-watch-sprite { width: 44px; height: 44px; }
  .avatar.wide { width: 78px; }
  .list-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0 4px 12px; }
  .back { display: flex; align-items: center; gap: 4px; margin: -4px 0 8px -8px; }
  .back button { font: inherit; font-size: 14px; color: var(--nw-accent); background: none; border: 0; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; padding: 6px 8px; border-radius: 8px; }
  .back svg { width: 18px; height: 18px; fill: currentColor; }
  ha-form { display: block; }
  .toggle { display: flex; align-items: center; gap: 12px; }
  .toggle .text { flex: 1; min-width: 0; }
  .toggle .hint { margin: 2px 0 0; }
  .card > .toggle + .toggle { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--nw-line); }
  .chip.missing { color: var(--nw-bad); margin-top: 4px; }
  .chip.missing .dot { background: var(--nw-bad); }
  .grid .toggle { gap: 10px; font-size: 14px; }
  .preview { display: flex; justify-content: center; margin-bottom: 12px; }
  .preview neighborhood-watch-sprite { width: 96px; height: 96px; }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
`;

const TYPE = "neighborhood_watch/alerts";
let view = null;

// ask: this page's request to Home Assistant. settings(): opens "Alerts and people" below.
export function mountAlerts(host, ask, settings) {
  if (view) return view.sync();
  const root = host.shadowRoot || host.attachShadow({ mode: "open" });
  root.innerHTML = `<style>${BASE}</style><div id="box"></div>`;
  const hass = {
    states: {},
    async callWS({ type, ...data }) {
      const got = await ask({ kind: "ws", type, data });
      if (got.result === undefined) {
        const why = got.offline ? "Home Assistant isn't connected." : got.error || "Home Assistant didn't answer.";
        throw new Error(why);
      }
      // People's pictures live in Home Assistant, behind its sign-in: initials here.
      if (type === TYPE) for (const p of [...(got.result.people || []), ...(got.result.others || [])]) p.picture = null;
      return got.result;
    },
  };
  const panel = {
    _hass: hass,
    // After a save that reloads the integration: wait until it answers again.
    async _loadRoster(after) {
      if (!after) return;
      for (let n = 0; n < 20; n++) {
        await new Promise((r) => setTimeout(r, 700));
        const got = await ask({ kind: "ws", type: TYPE, data: {} }).catch(() => ({}));
        if (got.result?.loaded) return;
      }
    },
    _edit: () => settings(),
  };
  view = new AlertsView(panel, root.getElementById("box"));
  return view.load();
}

export function unmountAlerts(host, text) {
  view?.close();
  view = null;
  const root = host.shadowRoot || host.attachShadow({ mode: "open" });
  root.innerHTML = `<style>${BASE}</style><div class="hint">${text}</div>`;
}
