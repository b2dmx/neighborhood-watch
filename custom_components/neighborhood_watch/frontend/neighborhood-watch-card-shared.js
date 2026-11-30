// Names and small helpers the card's files share.
export const DOMAIN = "neighborhood_watch";
// Signed photo links, shared by every card on the page: path -> {url, exp}, and the requests under way.
export const SIGNED = new Map();
export const SIGNING = new Map();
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
