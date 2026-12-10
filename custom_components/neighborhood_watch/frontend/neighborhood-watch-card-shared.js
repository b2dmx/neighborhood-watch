// Names and small helpers the card's files share.
export const DOMAIN = "neighborhood_watch";
// Signed photo links, shared by every card on the page: path -> {url, exp}, and the requests under way.
export const SIGNED = new Map();
export const SIGNING = new Map();
// The links last a day and are kept between visits: the address then stays the same, so the
// browser shows the pictures it already has instead of asking for them again.
// Home Assistant signs with a secret it makes anew each time it starts, so kept links only work
// until it restarts (and a dead one is logged there as a failed login). The integration gives
// each start a mark ("boot"); kept links are used only while that mark is the same.
const SIGN_KEY = "neighborhood-watch-card-signed-2";
try {
  localStorage.removeItem("neighborhood-watch-card-signed"); // kept without a mark (0.41)
} catch (e) {}
let boot = null;
export function useBoot(mark) {
  if (!mark || mark === boot) return;
  boot = mark;
  try {
    const kept = JSON.parse(localStorage.getItem(SIGN_KEY) || "{}") || {};
    if (kept.boot !== mark) return;
    for (const [path, link] of Object.entries(kept.links || {}))
      if (link?.exp - Date.now() > 3600e3 && !SIGNED.has(path)) SIGNED.set(path, link);
  } catch (e) {}
}
let saving = null;
export function keepSigned() {
  clearTimeout(saving);
  saving = setTimeout(() => {
    if (!boot) return;
    try {
      const now = Date.now();
      const live = [...SIGNED].filter(([, link]) => link.exp - now > 3600e3).slice(-400);
      localStorage.setItem(SIGN_KEY, JSON.stringify({ boot, links: Object.fromEntries(live) }));
    } catch (e) {}
  }, 800);
}
export const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

export function ago(iso) {
  if (!iso || iso === "unknown" || iso === "unavailable") return "";
  const secs = (Date.now() - new Date(iso).getTime()) / 1000;
  if (Number.isNaN(secs)) return "";
  if (secs < 90) return "just now";
  const mins = secs / 60;
  if (mins < 90) return `${Math.round(mins)} min ago`;
  const hours = mins / 60;
  if (hours < 36) return `${Math.round(hours)} h ago`;
  return `${Math.round(hours / 24)} d ago`;
}

export function clock(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

export const FOLD_KEY = "neighborhood-watch-card-folded";
// "Nothing" with a person or a car in the picture says so.
export const seenText = (it) => {
  const words = ((it?.animal === "Nothing" && it.seen) || []).map((k) => ({ person: "person", vehicle: "car" })[k]).filter(Boolean);
  return words.length ? ` · ${words.join(" and ")} seen` : "";
};
export const ACT_PAGE = 20; // visits shown at first in Activity, and added by Show more
export function dayName(iso) {
  const d = new Date(iso);
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
  return days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
}
export const UNDO_MS = 60e3; // how long the Undo bar is offered
export const PICKED_KEY = "neighborhood-watch-card-picked"; // when each answer was last given here
export const picked = () => {
  try {
    return JSON.parse(localStorage.getItem(PICKED_KEY) || "{}") || {};
  } catch (e) {
    return {};
  }
};
// Answers that say there is something to draw a box around.
export const needsBox = (answer) =>
  !["right", "unsure", "wrong", "other", "Nothing", "Leaves or wind", "Bug or spider", "Light or shadow"].includes(answer);
export const TYPE_IT = "__type__"; // the "It was…" choice that opens a box to type an answer
// How a sighting is listed in To review: a change means it's waiting again after an answer.
export const listedAs = (it) => `${it.animal}|${it.confidence}`;
// Typed words that are the buttons' answers, not something it was ("none" and "nothing" mean Nothing).
export const TYPED_RESERVED = ["right", "wrong", "unsure", "not sure", "skip", "maybe", "other"];
