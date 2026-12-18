"""Pure decision logic: no Home Assistant imports, so it can be tested on its own.

Everything here is a straight port of the rules the automation version proved out:
answer tidying, when a second opinion runs, how two answers become one verdict, what
"counts", cooldowns, the night window, the prompt and the night summary.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from hashlib import sha256
import re

HIGH = "high"
MEDIUM = "medium"
LOW = "low"
LEVELS = (HIGH, MEDIUM, LOW)

PATTERNS = ("blotchy", "uniform", "striped", "na")
BASES = ("white", "grey", "black", "na")

NOTHING = "Nothing"
UNSURE_NOTHING = "None|low|na|na|"
NO_ANSWER = "No answer"  # every model failed: unknown, not "nothing"; waits in To review

# Asked of every model after its answer line, so a photo can be cropped to the animal (and
# the detector can learn from it) even when the local detector finds nothing.
BOX_REQUEST = (
    "AFTER that answer line, add ONE more line: BOX ymin,xmin,ymax,xmax - where the animal you "
    "named is in the FIRST image, as whole numbers from 0 to 1000 of its height and width. "
    "Write BOX none if you named no animal."
)
_BOX = re.compile(r"\bBOX\b\s*:?\s*\[?\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", re.IGNORECASE)
_BOX_LINE = re.compile(r"\bBOX\b\s*:?[^|\n]*", re.IGNORECASE)

DEFAULT_WILDLIFE = (
    "Squirrel",
    "Chipmunk",
    "Opossum",
    "Raccoon",
    "Groundhog",
    "Fox",
    "Coyote",
    "Dog",
    "Chicken",
    "Bird",
    "Deer",
    "Stoat",
)

# Not visitors worth remembering: these never make a camera's "last real animal" (which
# picks that camera's cooldown) and never show as a camera's current animal.
NOT_VISITORS = frozenset(
    {
        "nothing",
        "none",
        "no answer",
        "bug",
        "spider",
        "insect",
        "moth",
        "web",
        "spider web",
        "cobweb",
        "leaf",
        "leaves",
        "shadow",
        "light",
        "reflection",
        "headlights",
        "rain",
        "snow",
        "plant",
        "grass",
        "branch",
        "flag",
        "car",
        "vehicle",
        "truck",
        "trash can",
        "person",
        "people",
        "human",
        "groundhog",
        "bird",
        "deer",
        "squirrel",
        "chipmunk",
        "chicken",
    }
)
# Real animals that never alert or count as visitors (they still show as wildlife).
HARMLESS = frozenset({"groundhog", "bird", "deer", "squirrel", "chipmunk", "chicken"})
NOT_ANIMALS = NOT_VISITORS - HARMLESS


def is_wildlife(animal: str, named: Iterable[str]) -> bool:
    """An animal that isn't one of yours: a raccoon, a groundhog, a heron."""
    key = animal.strip().lower()
    return bool(key) and key not in named and key not in NOT_ANIMALS and not is_unknown(animal)

# --- answers ----------------------------------------------------------------------


def is_unknown(name: str) -> bool:
    """'Unknown Cat', 'Unknown Dog': an animal of a known kind that matches none of yours."""
    n = name.strip().lower()
    return n.startswith("unknown ") and len(n) > len("unknown ")


def parse_box(raw: str | None) -> tuple[float, float, float, float] | None:
    """The BOX line of a reply as (x1, y1, x2, y2), each 0-1 of the image; None if missing
    or nonsense."""
    found = _BOX.search(str(raw or ""))
    if not found:
        return None
    y1, x1, y2, x2 = (int(v) for v in found.groups())
    if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000) or (x2 - x1) * (y2 - y1) >= 990000:
        return None  # out of range, empty, or the whole frame (no help to a crop)
    return (x1 / 1000, y1 / 1000, x2 / 1000, y2 / 1000)


def tidy(raw: str | None) -> str:
    """Clean a model reply into `Name|confidence|pattern|base|description`.

    Strips markdown (``` ** ` ") and a leading label such as "Answer:". The first line
    holding a pipe wins. A reply with no pipe at all is an unsure "nothing". An empty
    reply stays empty (no answer).
    """
    text = _BOX_LINE.sub("", str(raw or ""))  # the BOX line is read by parse_box
    for junk in ("```", "**", "`", '"'):
        text = text.replace(junk, "")
    text = text.strip()
    if not text:
        return ""
    rows = [row.strip() for row in text.split("\n") if "|" in row]
    row = (rows[0] if rows else text).strip()
    parts = row.split("|")
    if len(parts) < 2:
        return UNSURE_NOTHING
    name = parts[0].split(":")[-1].strip()
    return "|".join([name, *parts[1:]]).strip()


@dataclass(frozen=True)
class Answer:
    name: str  # lower case
    confidence: str  # as given, lower case (may be junk)
    pattern: str
    base: str
    description: str

    @classmethod
    def parse(cls, tidied: str) -> Answer | None:
        if not tidied:
            return None
        parts = [p.strip() for p in tidied.split("|", 4)]
        parts += [""] * (5 - len(parts))
        return cls(
            name=parts[0].lower(),
            confidence=parts[1].lower() or LOW,
            pattern=parts[2].lower() or "na",
            base=parts[3].lower() or "na",
            description=parts[4],
        )


@dataclass(frozen=True)
class AnimalRule:
    """What the decision needs to know about one known animal."""

    name: str
    priority: bool = False  # never miss, never falsely confirm (Luna)
    always_strict: bool = False  # counts only when both models agree at high (Pepper)
    pattern: str = "na"  # expected coat pattern; checked for priority animals
    base: str = "na"  # expected dominant tone; checked for priority animals

    @property
    def key(self) -> str:
        return self.name.lower()


def needs_second_opinion(
    first: str, priority: Iterable[str], strict: Iterable[str]
) -> bool:
    """A second model looks when the first named a priority, strict or unknown cat,
    was unsure, said an unsure "nothing", or nobody answered."""
    answer = Answer.parse(first)
    if answer is None:
        return True
    special = {*priority, *strict}
    return (
        answer.name in special
        or is_unknown(answer.name)
        or answer.confidence not in (HIGH, MEDIUM)
        or (answer.name == "none" and answer.confidence != HIGH)
    )


@dataclass
class Verdict:
    animal: str
    confidence: str
    pattern: str
    description: str
    priority_candidate: str  # the priority animal either model named, or ""
    first_look_said: str  # tidied, lower case
    second_opinion_said: str  # tidied
    named: tuple[str, ...] = ()  # lower-case names either model said
    unchecked: bool = False  # a priority animal nobody could double-check: alerts, but not counted
    base: str = "na"  # the coat's main tone the deciding model saw (for drawing an unknown animal)
    box: tuple[float, float, float, float] | None = None  # where the AI saw it (0-1 x1,y1,x2,y2)


def _level(value: str) -> str:
    value = re.sub(r"[^a-z]", "", value.lower())
    return value if value in LEVELS else LOW


def _display(name: str, rules: Mapping[str, AnimalRule]) -> str:
    rule = rules.get(name.lower())
    if rule:
        return rule.name
    return name.strip().title()


def decide(
    first: str,
    second: str,
    rules: Mapping[str, AnimalRule],
    strict: Iterable[str] = (),
    unconfirmed: bool = False,
) -> Verdict:
    """Turn the tidied first look and second opinion into one verdict.

    `rules` maps lower-case names to known animals; `strict` holds the lower-case names
    that need both models at high (always-strict animals plus recently absent ones).
    `unconfirmed` = the first look came from a backup model and no second opinion could
    be had: its answer is capped at medium.
    """
    strict = {s.lower() for s in strict} | {k for k, r in rules.items() if r.always_strict}
    first_said = first.lower()
    used = second or first or UNSURE_NOTHING
    final = Answer.parse(used) or Answer.parse(UNSURE_NOTHING)
    look = Answer.parse(first_said)
    second_ran = bool(second)

    name = final.name
    rule = rules.get(name)
    confidence = _level(final.confidence)

    # Priority double-check: both models must name it AND see its coat.
    priority_level = None
    if rule and rule.priority:

        def coat_ok(answer: Answer | None) -> bool:
            if answer is None:
                return False
            pattern_ok = rule.pattern == "na" or answer.pattern == rule.pattern
            base_ok = rule.base == "na" or answer.base == rule.base
            return pattern_ok and base_ok

        first_level = _level(look.confidence) if look else LOW
        if not second_ran:
            priority_level = (
                MEDIUM
                if look and look.name == name and coat_ok(look) and first_level in (HIGH, MEDIUM)
                else LOW
            )
        elif not look or look.name != name or not coat_ok(look) or not coat_ok(final):
            priority_level = LOW
        elif first_level == HIGH and confidence == HIGH:
            priority_level = HIGH
        elif first_level in (HIGH, MEDIUM) and confidence in (HIGH, MEDIUM):
            priority_level = MEDIUM
        else:
            priority_level = LOW

    # Strict double-check: both models name it, both at high.
    strict_level = None
    if name in strict and not (rule and rule.priority):
        first_level = _level(look.confidence) if look else LOW
        strict_level = (
            HIGH
            if second_ran and look and look.name == name and first_level == HIGH and confidence == HIGH
            else LOW
        )

    first_name = look.name if look else ""
    disagree = first_name not in ("", "none") and not is_unknown(first_name) and first_name != name
    if disagree:
        confidence = LOW  # the two models disagree
    elif priority_level is not None:
        confidence = priority_level
    elif strict_level is not None:
        confidence = strict_level
    elif first_name == "none" and name not in ("none", "") and confidence == HIGH:
        confidence = MEDIUM  # the first look saw nothing
    if unconfirmed and not second_ran and confidence == HIGH:
        confidence = MEDIUM  # a backup model alone is never sure

    candidate = ""
    for option in (first_name, name):
        option_rule = rules.get(option)
        if option_rule and option_rule.priority:
            candidate = option_rule.name
            break

    display = _display(name, rules)
    pattern = final.pattern
    if disagree and candidate and candidate.lower() != name:
        # A split vote involving a priority animal stays that animal (at low), so it is
        # never hidden behind another name.
        display = candidate
        pattern = look.pattern if look and look.name == candidate.lower() else pattern
    lowered = display.lower()
    if not first and not second:
        display, confidence = NO_ANSWER, LOW  # nobody answered: not the same as "nothing"
    elif not display or "person" in lowered or "human" in lowered or "none" in lowered:
        display = NOTHING

    description = ""
    if is_unknown(display) and final.description:
        description = final.description[:90]

    return Verdict(
        animal=display,
        confidence=confidence,
        pattern=pattern if pattern in PATTERNS else "na",
        description=description,
        priority_candidate=candidate,
        first_look_said=first_said,
        second_opinion_said=second,
        named=tuple(dict.fromkeys(n for n in (first_name, name) if n and n != "none")),
        base=final.base if final.base in BASES else "na",
    )


def names_animal(tidied: str) -> bool:
    """The answer names an animal worth double-checking (not nothing, a bug or harmless
    small wildlife)."""
    answer = Answer.parse(tidied)
    return bool(answer and answer.name and answer.name not in NOT_VISITORS)


# --- what counts ------------------------------------------------------------------


def counts(verdict: Verdict, rules: Mapping[str, AnimalRule]) -> bool:
    """Known animals count at medium or high (always-strict ones at high only);
    everything else always counts."""
    rule = rules.get(verdict.animal.lower())
    if rule is None:
        return True
    if rule.always_strict:
        return verdict.confidence == HIGH
    return verdict.confidence in (HIGH, MEDIUM)


def is_visitor(verdict: Verdict, rules: Mapping[str, AnimalRule], wildlife: Iterable[str]) -> bool:
    """A real animal worth showing as a camera's current animal."""
    if not counts(verdict, rules):
        return False
    name = verdict.animal.lower()
    return (
        name in rules
        or is_unknown(verdict.animal)
        or name in {w.lower() for w in wildlife}
    )


def is_noteworthy(verdict: Verdict, rules: Mapping[str, AnimalRule]) -> bool:
    """Becomes the camera's "last real animal" (which sets its cooldown).

    A low-confidence priority animal does not: it must not stretch the cooldown.
    """
    name = verdict.animal.lower()
    if name in NOT_VISITORS:
        return False
    rule = rules.get(name)
    return not (rule and rule.priority and verdict.confidence == LOW)


def is_cat_for_log(verdict: Verdict, rules: Mapping[str, AnimalRule]) -> bool:
    """Goes in the night summary: known animals that count, and every Unknown Cat."""
    return is_unknown(verdict.animal) or (
        verdict.animal.lower() in rules and counts(verdict, rules)
    )


ACTIVITY_GAP = timedelta(minutes=10)  # checks of one thing at one camera closer than this are one visit
_PEOPLE = frozenset({"person", "people", "human"})
_CARS = frozenset({"car", "vehicle", "truck"})


def _seen_label(row: Mapping) -> str | None:
    """What a sighting showed, in words; None for nothing worth listing."""
    name = str(row.get("animal") or "").strip()
    key = name.lower()
    if key in _PEOPLE:
        return "Person"
    if key in _CARS:
        return "Car"
    if name == NOTHING:
        reason = str(row.get("empty_reason") or "").lower()
        # Once you've answered, only what you said counts, not what the detector saw.
        found = [reason] if reason else [] if row.get("user") == "corrected" else list(row.get("seen") or [])
        words = [w for k, w in (("person", "Person"), ("car", "Car"), ("vehicle", "Car")) if k in found]
        return " and ".join(dict.fromkeys(words)) or None
    if not name or key in NOT_ANIMALS:
        return None
    return name


def activity(rows: Iterable[Mapping], since: datetime) -> list[dict]:
    """Visits since then, newest first: what was seen, where, from the first to the last check
    of it. Rows come oldest first. Old footage (scans) and answers of "not that" are left out."""
    visits: list[dict] = []
    open_: dict[tuple, dict] = {}
    for row in rows:
        try:
            at = datetime.fromisoformat(str(row.get("time")))
        except ValueError:
            continue
        label = _seen_label(row)
        if at < since or label is None or row.get("scan") or row.get("wrong"):
            continue
        key = (label, row.get("camera"))
        visit = open_.get(key)
        if visit is None or at - visit["_end"] > ACTIVITY_GAP:
            visit = open_[key] = {
                "animal": label, "where": row.get("where", ""), "start": row["time"], "checks": 0,
                "reviewed": 0, "unsure": 0, "sure": False, "rows": [],
            }
            visits.append(visit)
        visit["_end"], visit["end"] = at, row["time"]
        visit["checks"] += 1
        visit["reviewed"] += row.get("user") in ("right", "corrected")
        visit["unsure"] += row.get("user") == "unsure"
        visit["sure"] = visit["sure"] or bool(row.get("counted") and row.get("confidence") != LOW)
        visit["rows"].append(row)
    for visit in visits:
        del visit["_end"]
        reviewed, unsure, sure = visit.pop("reviewed"), visit.pop("unsure"), visit.pop("sure")
        visit["status"] = (
            "reviewed" if reviewed == visit["checks"]
            else "partly reviewed" if reviewed
            else "not sure" if unsure
            else "unreviewed" if sure
            else "possible"
        )
    visits.sort(key=lambda v: v["end"], reverse=True)
    return visits


def recently_absent(last_seen: datetime | None, now: datetime, days: float) -> bool:
    """Not seen (counted) for `days`. An animal never seen is absent until both models
    confirm it once (give a known last-seen when adding it to carry history over)."""
    if last_seen is None:
        return True
    return now - last_seen > timedelta(days=days)


# --- cooldowns and the night window -----------------------------------------------


@dataclass(frozen=True)
class Cooldown:
    minutes: float = 3
    after_priority_minutes: float = 0  # 0 = off
    missing_mode_minutes: float = 0  # 0 = off


def cooldown_window(rule: Cooldown, last_was_priority: bool, missing_mode: bool) -> timedelta:
    if missing_mode and rule.missing_mode_minutes:
        return timedelta(minutes=rule.missing_mode_minutes)
    if last_was_priority and rule.after_priority_minutes:
        return timedelta(minutes=rule.after_priority_minutes)
    return timedelta(minutes=rule.minutes)


def may_check(
    now: datetime,
    last_check: datetime | None,
    window: timedelta,
    reopeners: Iterable[datetime | None] = (),
) -> bool:
    """Outside the cooldown, or a reopening camera was checked since this one was."""
    if last_check is None or now - last_check >= window:
        return True
    return any(t is not None and t > last_check for t in reopeners)


def in_time_window(now: time, start: time, end: time) -> bool:
    if start <= end:
        return start <= now < end
    return now >= start or now < end


def in_schedule(now: datetime, start: time | None, end: time | None, days: Iterable[int] = ()) -> bool:
    """Inside a daily window on its days. No times: all day. `days`: weekdays (0 = Monday)
    the window starts on; none: every day. A window past midnight belongs to the day it
    started on."""
    days = set(days)
    day = now.weekday()
    if start is not None and end is not None and start != end:
        clock_now = now.time()
        if not in_time_window(clock_now, start, end):
            return False
        if start > end and clock_now < end:
            day = (day - 1) % 7
    return not days or day in days


def is_night(now: time, start: time, end: time, dark: bool, use_dark: bool = True) -> bool:
    """Whichever is wider: the clock window, or sun-down."""
    return in_time_window(now, start, end) or (use_dark and dark)


# --- prompt -----------------------------------------------------------------------

DEFAULT_INSTRUCTIONS = (
    "Identify what is in this image from the {location} camera. It may be a normal colour image or a "
    "night-vision/infrared one; porch lights can make a night frame full colour. "
    "Return EXACTLY five values separated by pipe characters: Name|confidence|pattern|base|description. "
    "Never put a pipe character inside a value. "
    "confidence is high, medium, or low - use low if the subject is small, blurry, partially visible, or you are unsure. "
    "pattern is the COAT PATTERN - tonal VARIATION across the body, not how bright it is: "
    "'blotchy' = distinct lighter and darker regions with visible boundaries (like a calico or a patched dog), "
    "'uniform' = one dominant tone (a few small markings still count as uniform), 'striped' = regular stripes, "
    "'na' = no animal or coat not visible. "
    "base is the DOMINANT tone covering MORE THAN HALF of the visible body: 'white', 'grey', 'black', or 'na'. "
    "Small white paws, a chest or a bib do NOT make the base white. "
    "description is EMPTY unless the Name starts with Unknown (see the UNKNOWN ANIMAL RULE). "
    "Judge only from what you can see. "
    "If you see a person, or the frame is empty or shows only plants, return None|high|na|na|. "
    "Do NOT force a name onto something that isn't clearly that animal. "
    "If it is an insect, spider, web, bird, shadow, leaf, vehicle or any object, NAME WHAT IT ACTUALLY IS "
    "(e.g. 'Spider', 'Bug', 'Bird', 'Leaf', 'Shadow') and use na for pattern and base. "
    "If the subject is ON or right next to the lens (fills most of the frame, no ground visible), it is almost "
    "certainly an insect - return Bug|high|na|na|. "
    "THE NAMED ANIMALS (tell them apart by their markings first; in infrared, colour is unreliable): {animals} "
    "OVEREXPOSURE RULE: an animal blown out into a featureless white blob by the infrared light cannot be judged "
    "(return 'uniform' and 'low'). Also return 'low' if the animal is motion-blurred or cut off by the frame edge. "
    "LOOK-ALIKES: wildlife is never one of the named animals. A raccoon has a dark mask across the eyes, a "
    "ringed bushy tail and a hunched body, and climbs; an opossum has a pale pointed face and a thin bare tail. "
    "If you see those, name the wildlife, even when its size or fur matches a named animal. "
    "{extra_rules} "
    "{absent}"
    "UNKNOWN ANIMAL RULE: use {unknown_kinds} ONLY if you clearly see that kind of animal matching none of the "
    "named animals. Then fill the description (max 12 words, no pipe character): size and build, fur length, "
    "pattern and markings. Name a colour only if the image clearly shows true colour; otherwise describe the tone "
    "(light-toned, mid-toned, dark-toned). Example: Unknown Cat|medium|striped|grey|stocky light-toned tabby with white paws. "
    "Listed wildlife (name these by kind): {wildlife}. For anything else, name the actual animal or object you see."
)

REQUIRED_PLACEHOLDERS = ("{animals}",)

# sha256 of every DEFAULT_INSTRUCTIONS ever shipped (stripped): a stored copy of one of
# them is no edit, so it is cleared and follows updates. Add the old text's hash here
# whenever DEFAULT_INSTRUCTIONS changes.
SHIPPED_INSTRUCTIONS = frozenset(
    {
        "fb11d22f87f563ad50325b46749df1086ae175079aed08ff974f3ca093387b30",  # 0.6.1 to 0.45.6
        "93dd8072cc6bdd8354eabd70eed30708bba0eedbbc677a5af6458d071e7703d6",  # 0.45.7 onwards
    }
)


def is_default_instructions(text: str) -> bool:
    """The text is the built-in instructions, today's or a shipped earlier version."""
    text = (text or "").strip()
    return text == DEFAULT_INSTRUCTIONS.strip() or sha256(text.encode()).hexdigest() in SHIPPED_INSTRUCTIONS


@dataclass(frozen=True)
class AnimalProfile:
    name: str
    description: str = ""
    tips: str = ""
    has_reference: bool = False


def _sentence(text: str) -> str:
    text = " ".join(text.split())
    if text and text[-1] not in ".!?":
        text += "."
    return text


def build_prompt(
    template: str,
    *,
    location: str,
    animals: Sequence[AnimalProfile],
    absent: Sequence[str] = (),
    visiting: Sequence[str] = (),
    wildlife: Sequence[str] = DEFAULT_WILDLIFE,
    extra_rules: str = "",
    references: Sequence[str] = (),
    unknown_kinds: Sequence[str] = ("cat", "dog"),
) -> str:
    """Fill the instructions template. Plain replace, so braces elsewhere are safe."""
    described = " ".join(
        _sentence(f"{a.name} - {a.description}".strip(" -")) + (f" {_sentence(a.tips)}" if a.tips else "")
        for a in animals
    )
    absent_line = ""
    if absent:
        prefer = (
            f"prefer a cat that has been visiting ({', '.join(visiting)})" if visiting else "prefer"
        )
        absent_line = (
            f"RECENTLY ABSENT CATS: {', '.join(absent)} - these have NOT been seen here lately. "
            "Only name one of them with very clear, unmistakable evidence; if unsure, "
            f"{prefer + ' or ' if visiting else ''}return low confidence. "
        )
    text = (
        template.replace("{location}", location)
        .replace("{animals}", described)
        .replace("{extra_rules}", _sentence(extra_rules) if extra_rules.strip() else "")
        .replace("{absent}", absent_line)
        .replace("{wildlife}", ", ".join(wildlife))
        .replace("{unknown_kinds}", " or ".join(f"'Unknown {k.title()}'" for k in unknown_kinds))
    )
    if references:
        text = (
            "The FIRST image is the camera frame to identify. The other images are reference "
            f"photos of known animals, in this order: {', '.join(references)}. Use them only to "
            "compare body shape, fur length and markings; never answer about a reference photo. "
            + text
        )
    return re.sub(r" {2,}", " ", text).strip()


# --- night summary ----------------------------------------------------------------


@dataclass
class Summary:
    text: str
    lines: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    places: dict[str, list[str]] = field(default_factory=dict)


def summarize(
    entries: Iterable[tuple[str, str] | tuple[str, str, bool]],
    order: Sequence[str],
    limit: int = 255,
) -> Summary:
    """`entries` = (animal, camera name[, possible]) for each logged sighting, any order.

    Known animals in roster order, each with its count and the cameras (first seen first);
    Unknown Cat last as a count only. Wildlife seen at low confidence still counts, as
    "possible": "Raccoon — 3 sightings (1 confirmed, 2 possible) (Yard)".
    """
    counts: dict[str, int] = {}
    possible: dict[str, int] = {}
    places: dict[str, list[str]] = {}
    for entry in entries:
        animal, where = entry[0], entry[1]
        if len(entry) > 2 and entry[2]:
            possible[animal] = possible.get(animal, 0) + 1
        counts[animal] = counts.get(animal, 0) + 1
        seen = places.setdefault(animal, [])
        if where and where not in seen:
            seen.append(where)
    lines = []
    for name in order:
        if counts.get(name):
            n = counts[name]
            maybe = possible.get(name, 0)
            split = ""
            if maybe:
                sure = f"{n - maybe} confirmed, " if n > maybe else ""
                split = f" ({sure}{maybe} possible)"
            lines.append(f"{name} — {n} sighting{'s' if n > 1 else ''}{split} ({', '.join(places[name])})")
    for name in sorted(k for k in counts if is_unknown(k)):
        n = counts[name]
        lines.append(f"{n} {name} sighting{'s' if n > 1 else ''}")
    text = "\n".join(lines) if lines else "No sightings last night."
    return Summary(text=text[:limit], lines=lines, counts=counts, places=places)


def clock(t: datetime) -> str:
    """9:05 PM — portable (no %-I)."""
    hour = t.hour % 12 or 12
    return f"{hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


# --- alerts ---------------------------------------------------------------------
#
# An alert is "what" x "where" x "how": which animals (by name, or a group such as any
# cat, any pet, any wildlife, pests, unknown animals, unsure motion, anything at all), at
# which cameras, from how sure, ringing through silent mode or not, every time or once per
# visit. Several alerts can cover one sighting: one notification goes out and the strongest
# setting wins (ringing over normal, every time over once per visit).
# Missing mode overrides everything.

NORMAL = "normal"
CRITICAL = "critical"
EVERY = "*"  # every camera

BUILTIN_PEST = "Pests"
BUILTIN_UNKNOWN = "Unknown animals"
BUILTIN_OTHER = "Other wildlife"
BUILTIN_MOTION = "Unsure motion"

AUDIENCE_ALL = "all"
AUDIENCE_MISSING = "missing"  # people who get missing-mode alerts
AUDIENCE_NOT_MISSING = "not_missing"  # everyone else (the missing-mode people already had theirs)

_ORDER = {LOW: 0, MEDIUM: 1, HIGH: 2}
BARS = {HIGH: "●●●", MEDIUM: "●●○", LOW: "●○○"}  # how sure the AI is, as signal bars


def cameras(value: Iterable[str] | str | None) -> frozenset[str] | str:
    """Normalise a stored camera list: '*' anywhere in it means every camera."""
    if value == EVERY:
        return EVERY
    items = frozenset(value or ())
    return EVERY if EVERY in items else items


def covers(where: frozenset[str] | str, slug: str) -> bool:
    return where == EVERY or slug in where


# What an alert can be about, besides a wildlife kind's lower-case name.
ANIMAL_PREFIX = "animal:"  # "animal:<slug>": one of yours (its slug survives a rename)
ANYTHING = "*"
ANY_PET = "pets"  # every animal of yours
ANY_WILDLIFE = "wildlife"  # every animal that isn't (pests included)
SPECIES_PREFIX = "species:"  # "species:cat": every animal of yours of that kind
TOKEN_PEST = "pest"
TOKEN_UNKNOWN = "unknown"
TOKEN_OTHER = "other"
TOKEN_MOTION = "motion"
BUILTIN_TOKENS = {
    TOKEN_PEST: BUILTIN_PEST,
    TOKEN_UNKNOWN: BUILTIN_UNKNOWN,
    TOKEN_OTHER: BUILTIN_OTHER,
    TOKEN_MOTION: BUILTIN_MOTION,
}


@dataclass(frozen=True)
class Named:
    """One of your animals, as the alerts see it."""

    name: str
    priority: bool = False  # tentative wording ("Possible ..."), never "detected"
    species: str = ""
    slug: str = ""

    @property
    def token(self) -> str:
        return f"{ANIMAL_PREFIX}{self.slug or slugish(self.name)}"


@dataclass(frozen=True)
class AlertSpec:
    """One alert: what, where and how."""

    id: str
    what: frozenset[str]
    where: frozenset[str] | str = EVERY
    ring: bool = False  # through silent mode
    sure: str = MEDIUM  # from how sure
    every: bool = False  # False: once per visit, then quiet updates
    exceptions: frozenset[str] = frozenset()  # lower-case names it never covers


@dataclass(frozen=True)
class Subject:
    """What a sighting is, for the alerts: the animal or the built-in it falls under."""

    name: str
    tokens: frozenset[str]
    priority: bool = False

    @property
    def key(self) -> str:
        return self.name.lower()


@dataclass(frozen=True)
class CameraRule:
    slug: str
    name: str


@dataclass(frozen=True)
class Alert:
    kind: str  # missing | priority | animal | motion
    title: str
    message: str
    tag: str
    urgency: str
    audience: str = AUDIENCE_ALL
    volume: float | None = None  # critical volume override (missing mode: full)
    subject: str = ""  # the subject's name, for per-person mutes and repeat tracking
    quiet: bool = False  # an update to an alert already sent: no sound


def subject_of(v: Verdict, animals: Mapping[str, Named], pests: Iterable[str] = ()) -> Subject | None:
    """What a verdict is; None for things that never alert (a confident "nothing", bugs,
    leaves, shadows). `animals` by lower-case name; `pests` = lower-case kinds on the pest list."""
    key = v.animal.lower()
    if key in animals:
        a = animals[key]
        tokens = {a.token, ANY_PET, ANYTHING}
        if a.species:
            tokens.add(f"{SPECIES_PREFIX}{a.species.lower()}")
        return Subject(a.name, frozenset(tokens), a.priority)
    if key in pests:
        return Subject(BUILTIN_PEST, frozenset({key, TOKEN_PEST, ANY_WILDLIFE, ANYTHING}))
    if is_unknown(v.animal):
        return Subject(BUILTIN_UNKNOWN, frozenset({TOKEN_UNKNOWN, ANYTHING}))
    if v.animal in (NOTHING, NO_ANSWER):
        if v.confidence == HIGH:
            return None
        return Subject(BUILTIN_MOTION, frozenset({TOKEN_MOTION, ANYTHING}))
    if key in NOT_VISITORS:
        return None
    return Subject(BUILTIN_OTHER, frozenset({key, TOKEN_OTHER, ANY_WILDLIFE, ANYTHING}))


def matching(
    specs: Iterable[AlertSpec], subject: Subject, v: Verdict, slug: str
) -> list[AlertSpec]:
    """The alerts that cover this sighting at this camera."""
    names = {subject.key, v.animal.lower()}
    is_motion = subject.name == BUILTIN_MOTION
    return [
        s
        for s in specs
        if s.what & subject.tokens
        and covers(s.where, slug)
        and not (s.exceptions & names)
        and (is_motion or _ORDER[_level(v.confidence)] >= _ORDER[_level(s.sure)])
    ]


def plan_alerts(
    v: Verdict,
    camera: CameraRule,
    animals: Mapping[str, Named],
    specs: Iterable[AlertSpec],
    missing: Iterable[str],
    when: str,
    test: bool = False,
    repeat: bool = False,
    pests: Iterable[str] = (),
    deterred: bool = False,
) -> list[Alert]:
    """What one person hears about a sighting and how loudly. `specs` = the alerts they get.

    `missing` = lower-case names of animals in missing mode. `repeat` = this subject
    already alerted at this camera within its repeat window. `deterred` = the camera's
    lights were turned on to scare a pest off.
    """
    prefix = "TEST · " if test else ""
    where = camera.name
    conf = v.confidence
    # The title says what and where; the message is just when and how sure (signal bars).
    line = f"{when} · {BARS[_level(conf)]}"
    alerts: list[Alert] = []

    def tentative(name: str) -> tuple[str, str]:
        return f"{prefix}Possible {name} — {where}", line

    # Missing mode: ANY possible sighting, either model, any confidence, any camera.
    missing_name = next(
        (animals[n].name for n in v.named if n in missing and n in animals), ""
    )
    if missing_name:
        title, message = f"{prefix}Missing: possible {missing_name} — {where}", line
        alerts.append(
            Alert(
                "missing", title, message, f"missing_{camera.slug}", CRITICAL,
                AUDIENCE_MISSING, 1.0, missing_name,
            )
        )

    subject = subject_of(v, animals, frozenset(pests))
    if subject is None:
        return alerts
    matched = matching(specs, subject, v, camera.slug)
    if not matched:
        return alerts
    is_motion = subject.name == BUILTIN_MOTION

    if is_motion:
        title = f"{prefix}Unsure motion — {where}"
        message = f"{when} · Couldn't tell what"
    elif subject.priority:
        title, message = tentative(v.animal)
    else:
        message = line
        if subject.name == BUILTIN_PEST:
            title = f"{prefix}Pest: {'' if conf == HIGH else 'possible '}{v.animal} — {where}"
            message += " · Lights on" if deterred else ""
        else:
            title = f"{prefix}{'' if conf == HIGH else 'Possible '}{v.animal} — {where}"
        if v.description:
            message += f"\nLooks like: {v.description}"
    audience = AUDIENCE_NOT_MISSING if missing_name and missing_name == v.animal else AUDIENCE_ALL
    alerts.append(
        Alert(
            "priority" if subject.priority else ("motion" if is_motion else "animal"),
            title,
            message,
            f"{camera.slug}_{slugish(subject.name)}",
            CRITICAL if any(s.ring for s in matched) else NORMAL,
            audience,
            None,
            subject.name,
            quiet=repeat and not any(s.every for s in matched),
        )
    )
    return alerts


def slugish(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def same_visit(last: datetime | None, now: datetime, check_gap_minutes: float, slack_minutes: float = 10) -> bool:
    """Seen again at the same camera before the visit could have ended: the gap since the
    last sighting is within the camera's cooldown (checks can't come sooner) plus slack."""
    if last is None:
        return False
    return now - last <= timedelta(minutes=check_gap_minutes + slack_minutes)
