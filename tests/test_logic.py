"""Logic tests. Run: py -3 -m pytest tests (Home Assistant is not needed)."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import importlib.util
from pathlib import Path
import sys

_path = Path(__file__).parents[1] / "custom_components" / "neighborhood_watch" / "logic.py"
_spec = importlib.util.spec_from_file_location("nw_logic", _path)
logic = importlib.util.module_from_spec(_spec)
sys.modules["nw_logic"] = logic
_spec.loader.exec_module(logic)

RULES = {
    r.key: r
    for r in (
        logic.AnimalRule("Luna", priority=True, pattern="blotchy", base="white"),
        logic.AnimalRule("Ziggy"),
        logic.AnimalRule("Coco"),
        logic.AnimalRule("Oscar"),
        logic.AnimalRule("Pepper", always_strict=True),
        logic.AnimalRule("Milo"),
    )
}
PRIORITY = {"luna"}


def decide(first: str, second: str = "", strict=()):
    return logic.decide(logic.tidy(first), logic.tidy(second), RULES, strict)


# --- tidying ----------------------------------------------------------------------


def test_markdown_bold_parses_as_luna():
    v = decide("**Luna**|medium|blotchy|white|")
    assert v.animal == "Luna"
    assert v.first_look_said == "luna|medium|blotchy|white|"


def test_fenced_and_labelled_answers_parse():
    assert logic.tidy("```\nAnswer: Luna|high|blotchy|white|\n```") == "Luna|high|blotchy|white|"
    assert logic.tidy('"Milo|high|uniform|black|"') == "Milo|high|uniform|black|"


def test_reply_without_pipes_is_unsure_nothing():
    assert logic.tidy("I can't tell what this is.") == "None|low|na|na|"
    assert logic.tidy("") == ""
    assert logic.tidy(None) == ""


def test_first_line_with_pipe_wins():
    assert logic.tidy("Looking at the image:\nOscar|high|uniform|grey|\nextra") == "Oscar|high|uniform|grey|"


# --- second opinion ---------------------------------------------------------------


def test_second_opinion_triggers():
    tidy = logic.tidy
    assert logic.needs_second_opinion(tidy("Luna|high|blotchy|white|"), PRIORITY, {"pepper"})
    assert logic.needs_second_opinion(tidy("Pepper|high|uniform|black|"), PRIORITY, {"pepper"})
    assert logic.needs_second_opinion(tidy("Unknown Cat|high|striped|grey|tabby"), PRIORITY, set())
    assert logic.needs_second_opinion(tidy("Oscar|low|uniform|grey|"), PRIORITY, set())
    assert logic.needs_second_opinion(tidy("None|medium|na|na|"), PRIORITY, set())
    assert logic.needs_second_opinion("", PRIORITY, set())
    assert logic.needs_second_opinion(tidy("Ziggy|high|uniform|grey|"), PRIORITY, {"ziggy"})
    assert not logic.needs_second_opinion(tidy("Oscar|high|uniform|grey|"), PRIORITY, set())
    assert not logic.needs_second_opinion(tidy("None|high|na|na|"), PRIORITY, set())
    assert not logic.needs_second_opinion(tidy("Raccoon|medium|striped|grey|"), PRIORITY, set())


# --- priority animal (Luna) ------------------------------------------------------


def test_luna_high_needs_both_high_with_coat():
    v = decide("Luna|high|blotchy|white|", "Luna|high|blotchy|white|")
    assert (v.animal, v.confidence, v.priority_candidate) == ("Luna", "high", "Luna")


def test_luna_medium_when_either_is_medium():
    assert decide("Luna|medium|blotchy|white|", "Luna|high|blotchy|white|").confidence == "medium"
    assert decide("Luna|high|blotchy|white|", "Luna|medium|blotchy|white|").confidence == "medium"


def test_luna_low_when_coat_mismatch():
    assert decide("Luna|high|uniform|white|", "Luna|high|blotchy|white|").confidence == "low"
    assert decide("Luna|high|blotchy|white|", "Luna|high|blotchy|grey|").confidence == "low"


def test_luna_without_second_opinion_caps_at_medium():
    v = decide("Luna|high|blotchy|white|", "")
    assert v.confidence == "medium"
    assert decide("Luna|low|blotchy|white|", "").confidence == "low"


def test_luna_only_second_named_is_low_but_candidate():
    v = decide("Oscar|low|uniform|grey|", "Luna|high|blotchy|white|")
    assert v.animal == "Luna"
    assert v.confidence == "low"
    assert v.priority_candidate == "Luna"


def test_luna_named_first_only_is_candidate():
    v = decide("Luna|low|blotchy|white|", "Oscar|high|uniform|grey|")
    assert v.animal == "Luna"  # a split vote involving the priority animal stays her
    assert v.pattern == "blotchy"
    assert v.confidence == "low"  # disagreement
    assert v.priority_candidate == "Luna"


def test_nobody_answered_first_luna_from_second_is_low():
    v = decide("", "Luna|high|blotchy|white|")
    assert v.confidence == "low"


# --- strict animals ---------------------------------------------------------------


def test_pepper_counts_only_when_both_high():
    assert decide("Pepper|high|uniform|black|", "Pepper|high|uniform|black|").confidence == "high"
    assert decide("Pepper|high|uniform|black|", "Pepper|medium|uniform|black|").confidence == "low"
    assert decide("Pepper|high|uniform|black|", "").confidence == "low"


def test_recently_absent_named_by_one_model_is_low_and_not_tracked():
    v = decide("Ziggy|high|uniform|grey|", "Milo|high|uniform|black|", strict={"ziggy"})
    assert v.confidence == "low"
    v = decide("Milo|high|uniform|black|", "Ziggy|high|uniform|grey|", strict={"ziggy"})
    assert (v.animal, v.confidence) == ("Ziggy", "low")
    assert not logic.counts(v, RULES)


def test_recently_absent_confirmed_by_both():
    v = decide("Coco|high|striped|grey|", "Coco|high|striped|grey|", strict={"coco"})
    assert v.confidence == "high"
    assert logic.counts(v, RULES)


# --- general rules ----------------------------------------------------------------


def test_disagreement_is_low():
    assert decide("Oscar|high|uniform|grey|", "Raccoon|high|na|na|").confidence == "low"


def test_first_saw_nothing_caps_second_high_at_medium():
    v = decide("None|low|na|na|", "Raccoon|high|striped|grey|")
    assert (v.animal, v.confidence) == ("Raccoon", "medium")


def test_unknown_first_does_not_force_disagreement():
    v = decide("Unknown Cat|low|striped|grey|tabby", "Oscar|high|uniform|grey|")
    assert (v.animal, v.confidence) == ("Oscar", "high")


def test_people_and_none_become_nothing():
    assert decide("Person|high|na|na|").animal == "Nothing"
    assert decide("None|high|na|na|").animal == "Nothing"
    assert decide("Human|high|na|na|").animal == "Nothing"


def test_all_models_failed_is_no_answer():
    v = decide("", "")
    assert (v.animal, v.confidence) == ("No answer", "low")
    assert not logic.is_wildlife(v.animal, set())
    # A reply with no pipe is still an unsure "nothing": someone did answer.
    assert decide("I can't tell").animal == "Nothing"


def test_box_line_is_read_and_kept_out_of_the_answer():
    raw = "Ziggy|high|uniform|grey|\nBOX 100,200,400,600"
    assert logic.tidy(raw) == "Ziggy|high|uniform|grey|"
    assert logic.parse_box(raw) == (0.2, 0.1, 0.6, 0.4)
    same_line = "Ziggy|high|uniform|grey| BOX: [100, 200, 400, 600]"
    assert logic.tidy(same_line) == "Ziggy|high|uniform|grey|"
    assert logic.parse_box(same_line) == (0.2, 0.1, 0.6, 0.4)
    for bad in ("BOX none", "BOX 500,500,400,600", "BOX 0,0,1000,1000", "BOX 1,2,3,4000", ""):
        assert logic.parse_box(bad) is None


def test_no_answer_alerts_like_unsure_motion():
    v = decide("", "")
    assert logic.subject_of(v, {}).name == logic.BUILTIN_MOTION


def test_unknown_cat_description_kept_and_trimmed():
    v = decide("Unknown Cat|medium|striped|grey|" + "x" * 200, "Unknown Cat|medium|striped|grey|" + "y" * 200)
    assert v.description == "y" * 90
    assert decide("Oscar|high|uniform|grey|ignored").description == ""


def test_junk_confidence_is_low():
    assert decide("Oscar|probably|uniform|grey|", "Oscar|probably|uniform|grey|").confidence == "low"


# --- counting -----------------------------------------------------------------------


def test_counts():
    assert logic.counts(decide("Oscar|medium|uniform|grey|"), RULES)
    assert not logic.counts(decide("Oscar|low|uniform|grey|", "Oscar|low|uniform|grey|"), RULES)
    assert logic.counts(decide("Raccoon|low|na|na|", "Raccoon|low|na|na|"), RULES)
    unknown = decide("Unknown Cat|low|na|na|small", "Unknown Cat|low|na|na|small")
    assert logic.is_cat_for_log(unknown, RULES)
    assert not logic.is_cat_for_log(decide("Raccoon|high|na|na|"), RULES)


def test_visitors_and_noteworthy():
    wildlife = logic.DEFAULT_WILDLIFE
    assert logic.is_visitor(decide("Raccoon|high|na|na|"), RULES, wildlife)
    assert not logic.is_visitor(decide("Spider|high|na|na|"), RULES, wildlife)
    assert not logic.is_noteworthy(decide("Squirrel|high|na|na|"), RULES)
    assert logic.is_noteworthy(decide("Raccoon|high|na|na|"), RULES)
    low_luna = decide("Luna|low|blotchy|white|", "Luna|low|blotchy|white|")
    assert not logic.is_noteworthy(low_luna, RULES)


def test_recently_absent_window():
    now = datetime(2026, 10, 13, 22, 0)
    assert logic.recently_absent(now - timedelta(days=15), now, 14)
    assert not logic.recently_absent(now - timedelta(days=3), now, 14)
    assert logic.recently_absent(None, now, 14)


# --- cooldowns and night --------------------------------------------------------------

GARAGE_COOLDOWN = logic.Cooldown(minutes=15, after_priority_minutes=30, missing_mode_minutes=2)


def test_garage_cooldown_windows():
    assert logic.cooldown_window(GARAGE_COOLDOWN, False, False) == timedelta(minutes=15)
    assert logic.cooldown_window(GARAGE_COOLDOWN, True, False) == timedelta(minutes=30)
    assert logic.cooldown_window(GARAGE_COOLDOWN, True, True) == timedelta(minutes=2)
    assert logic.cooldown_window(logic.Cooldown(3), True, True) == timedelta(minutes=3)


def test_driveway_reopens_garage():
    now = datetime(2026, 10, 13, 22, 0)
    last = now - timedelta(minutes=5)
    window = timedelta(minutes=15)
    assert not logic.may_check(now, last, window)
    assert not logic.may_check(now, last, window, [now - timedelta(minutes=6)])
    assert logic.may_check(now, last, window, [now - timedelta(minutes=1)])
    assert logic.may_check(now, None, window)
    assert logic.may_check(now, now - timedelta(minutes=15), window)


def test_night_window():
    start, end = time(20), time(8)
    assert logic.is_night(time(21), start, end, dark=False)
    assert logic.is_night(time(7, 59), start, end, dark=False)
    assert not logic.is_night(time(12), start, end, dark=False)
    assert logic.is_night(time(19, 30), start, end, dark=True)  # early sunset
    assert not logic.is_night(time(19, 30), start, end, dark=True, use_dark=False)


# --- prompt -------------------------------------------------------------------------


def test_prompt_lists_animals_absent_and_references():
    animals = [
        logic.AnimalProfile("Luna", "a CALICO, female", "LUNA RULE: must be mostly white"),
        logic.AnimalProfile("Milo", "PREDOMINANTLY BLACK body.", has_reference=True),
    ]
    text = logic.build_prompt(
        logic.DEFAULT_INSTRUCTIONS,
        location="Garage",
        animals=animals,
        absent=["Ziggy", "Pepper"],
        visiting=["Milo"],
        extra_rules="DARK-CAT RULE: white markings decide",
        references=["Milo"],
    )
    assert "from the Garage camera" in text
    assert "Luna - a CALICO, female. LUNA RULE: must be mostly white." in text
    assert "Milo - PREDOMINANTLY BLACK body." in text
    assert "RECENTLY ABSENT CATS: Ziggy, Pepper" in text
    assert "prefer a cat that has been visiting (Milo) or return low confidence" in text
    assert "DARK-CAT RULE: white markings decide." in text
    assert text.startswith("The FIRST image is the camera frame")
    assert "{" not in text and "  " not in text
    assert "Listed wildlife (name these by kind): Squirrel, Chipmunk" in text


def test_prompt_without_absent_or_extras():
    text = logic.build_prompt(logic.DEFAULT_INSTRUCTIONS, location="Yard", animals=[])
    assert "RECENTLY ABSENT" not in text
    assert "{" not in text


# --- summary ------------------------------------------------------------------------


def test_summary_order_counts_and_places():
    s = logic.summarize(
        [("Milo", "Yard"), ("Luna", "Garage"), ("Milo", "Shed"), ("Milo", "Yard"), ("Unknown Cat", "Yard")],
        ["Luna", "Ziggy", "Milo"],
    )
    assert s.lines == [
        "Luna — 1 sighting (Garage)",
        "Milo — 3 sightings (Yard, Shed)",
        "1 Unknown Cat sighting",
    ]
    assert logic.summarize([], ["Luna"]).text == "No sightings last night."


def test_summary_text_is_capped_but_lines_are_not():
    many = [("Milo", f"Camera {i}") for i in range(60)]
    s = logic.summarize(many, ["Milo"])
    assert len(s.text) == 255
    assert len(s.places["Milo"]) == 60


def test_clock():
    assert logic.clock(datetime(2026, 1, 1, 21, 5)) == "9:05 PM"
    assert logic.clock(datetime(2026, 1, 1, 0, 30)) == "12:30 AM"
    assert logic.clock(datetime(2026, 1, 1, 12, 0)) == "12:00 PM"


def test_split_vote_with_priority_from_second_model_stays_priority():
    v = decide("Luna|high|blotchy|white|", "Ziggy|medium|uniform|black|", strict={"ziggy"})
    assert (v.animal, v.confidence, v.priority_candidate) == ("Luna", "low", "Luna")
    assert not logic.counts(v, RULES)


def test_split_vote_without_priority_keeps_second_name():
    v = decide("Milo|high|uniform|black|", "Ziggy|medium|uniform|grey|")
    assert (v.animal, v.confidence) == ("Ziggy", "low")


def test_unconfirmed_backup_is_capped_at_medium():
    first = logic.tidy("Raccoon|high|na|na|")
    v = logic.decide(first, "", RULES, unconfirmed=True)
    assert (v.animal, v.confidence) == ("Raccoon", "medium")
    v = logic.decide(first, logic.tidy("Raccoon|high|na|na|"), RULES, unconfirmed=True)
    assert v.confidence == "high"  # confirmed by a second model


def test_names_animal():
    assert logic.names_animal(logic.tidy("Raccoon|high|na|na|"))
    assert logic.names_animal(logic.tidy("Milo|high|uniform|black|"))
    assert not logic.names_animal(logic.tidy("None|high|na|na|"))
    assert not logic.names_animal(logic.tidy("Spider Web|high|na|na|"))
    assert not logic.names_animal(logic.tidy("Squirrel|high|na|na|"))
    assert not logic.names_animal("")


# --- alerts -------------------------------------------------------------------------

E = logic.EVERY
GARAGE = logic.CameraRule("garage", "Garage")
PORCH = logic.CameraRule("patio", "Patio")
YARD = logic.CameraRule("yard", "Yard")
HOUSE = frozenset({"garage", "driveway", "side_gate"})
ANIMALS = {
    a.name.lower(): a
    for a in (
        logic.Named("Luna", priority=True, species="cat", slug="luna"),  # tentative wording
        logic.Named("Milo", species="cat", slug="milo"),
        logic.Named("Ziggy", species="dog", slug="ziggy"),
    )
}


def spec(*what, where=E, **how):
    return logic.AlertSpec("-".join(what), frozenset(what), where, **how)


SPECS = [
    spec("pets"),
    spec("raccoon", sure="low", every=True),
    spec("opossum", where=frozenset({"garage", "patio"}), sure="low"),
    spec("unknown"),
    spec("other", where=HOUSE, sure="low"),
    spec("motion", where=HOUSE),
]
# Rings for anything in the garage, except Luna.
GARAGE_RINGS = spec("*", where=frozenset({"garage"}), ring=True, sure="low", exceptions=frozenset({"luna"}))


def verdict(animal, confidence="high", named=(), description=""):
    return logic.Verdict(animal, confidence, "na", description, "", "", "", tuple(named or [animal.lower()]))


def plan(v, cam, specs=None, missing=(), **kw):
    return logic.plan_alerts(v, cam, ANIMALS, SPECS if specs is None else specs, missing, "9:05 PM", **kw)


def test_priority_medium_alerts_tentatively_low_is_silent():
    (a,) = plan(verdict("Luna", "medium"), YARD)
    assert (a.title, a.urgency) == ("Possible Luna — Yard", "normal")
    assert a.message == "9:05 PM · ●●○"
    assert plan(verdict("Luna", "low"), YARD) == []


def test_how_sure_keeps_low_guesses_off_phones():
    assert plan(verdict("Ziggy", "low"), GARAGE) == []
    (a,) = plan(verdict("Ziggy", "medium"), GARAGE)
    assert a.title == "Possible Ziggy — Garage"
    (a,) = plan(verdict("Milo"), YARD)
    assert a.message == "9:05 PM · ●●●"
    assert plan(verdict("Milo", "medium"), YARD, [spec("pets", sure="high")]) == []


def test_where_limits_an_alert_to_its_cameras():
    assert plan(verdict("Opossum"), YARD) == []
    assert plan(verdict("Opossum"), PORCH)[0].urgency == "normal"
    assert plan(verdict("Squirrel"), YARD) == []  # other wildlife: only around the house


def test_an_alert_is_for_one_or_more_animals_or_groups():
    cats = [spec("species:cat")]
    assert plan(verdict("Milo"), YARD, cats) and plan(verdict("Luna"), YARD, cats)
    assert plan(verdict("Ziggy"), YARD, cats) == []  # a dog
    both = [spec("animal:milo", "raccoon")]
    assert plan(verdict("Milo"), YARD, both) and plan(verdict("Raccoon"), YARD, both)
    assert plan(verdict("Luna"), YARD, both) == []
    wild = [spec("wildlife")]
    assert plan(verdict("Raccoon"), YARD, wild) and plan(verdict("Skunk"), YARD, wild, pests={"skunk"})
    assert plan(verdict("Milo"), YARD, wild) == [] and plan(verdict("Unknown Cat"), YARD, wild) == []
    assert plan(verdict("Milo"), YARD, []) == []  # no alert for it: nothing


def test_an_animal_keeps_its_alerts_when_renamed():
    renamed = {"shadow": logic.Named("Shadow", species="cat", slug="milo")}
    (a,) = logic.plan_alerts(verdict("Shadow"), YARD, renamed, [spec("animal:milo")], (), "9:05 PM")
    assert a.title == "Shadow — Yard"


def test_overlapping_alerts_send_one_and_the_strongest_wins():
    specs = [*SPECS, spec("animal:milo", where=frozenset({"garage"}), ring=True)]
    (a,) = plan(verdict("Milo"), GARAGE, specs)
    assert a.urgency == "critical"
    (a,) = plan(verdict("Milo"), YARD, specs)
    assert a.urgency == "normal"
    # Every time beats once per visit.
    (a,) = plan(verdict("Milo"), GARAGE, [*SPECS, spec("species:cat", every=True)], repeat=True)
    assert not a.quiet


def test_anything_at_a_camera_rings_except_who_is_left_out():
    specs = [*SPECS, GARAGE_RINGS]
    assert plan(verdict("Milo"), GARAGE, specs)[0].urgency == "critical"
    assert plan(verdict("Raccoon", "low"), GARAGE, specs)[0].urgency == "critical"
    assert plan(verdict("Unknown Cat", "medium"), GARAGE, specs)[0].urgency == "critical"
    assert plan(verdict("Nothing", "low"), GARAGE, specs)[0].urgency == "critical"
    assert plan(verdict("Ziggy", "low"), GARAGE, specs)[0].urgency == "critical"
    (a,) = plan(verdict("Luna", "high"), GARAGE, specs)
    assert a.urgency == "normal"  # Luna is left out of the garage one
    assert plan(verdict("Nothing", "high"), GARAGE, specs) == []  # a confident empty frame never alerts
    assert plan(verdict("Spider Web"), GARAGE, specs) == []
    # It covers what has no alert of its own.
    assert plan(verdict("Milo"), GARAGE, [GARAGE_RINGS])[0].urgency == "critical"
    assert plan(verdict("Milo"), YARD, [GARAGE_RINGS]) == []


def test_missing_mode_any_model_any_confidence_any_camera():
    # One model said Luna, the other Ziggy: the missing alert for Luna still goes out.
    v = verdict("Ziggy", "low", named=["luna", "ziggy"])
    alerts = plan(v, YARD, missing={"luna"})
    assert alerts[0].kind == "missing" and alerts[0].urgency == "critical" and alerts[0].volume == 1.0
    assert alerts[0].audience == "missing" and alerts[0].title == "Missing: possible Luna — Yard"
    # Even with no alert for her at all.
    assert plan(verdict("Luna", "low"), GARAGE, [], missing={"luna"})[0].kind == "missing"


def test_missing_mode_high_also_tells_everyone_else():
    missing, normal = plan(verdict("Luna", "high"), YARD, missing={"luna"})
    assert (missing.audience, normal.audience) == ("missing", "not_missing")


def test_missing_mode_for_any_named_animal():
    a, b = plan(verdict("Milo", "medium"), YARD, missing={"milo"})
    assert a.kind == "missing" and a.title == "Missing: possible Milo — Yard"
    assert b.audience == "not_missing"
    (a,) = plan(verdict("Milo", "low"), YARD, missing={"milo"})
    assert a.kind == "missing"


def test_repeat_once_per_visit_vs_every_time():
    (a,) = plan(verdict("Milo"), GARAGE, repeat=True)
    assert a.quiet
    (a,) = plan(verdict("Raccoon"), PORCH, repeat=True)
    assert not a.quiet
    (a,) = plan(verdict("Milo"), GARAGE, repeat=False)
    assert not a.quiet
    assert plan(verdict("Milo"), GARAGE)[0].tag == "garage_milo"


def test_builtins():
    (a,) = plan(verdict("Unknown Dog", "medium", description="big shaggy dog"), YARD)
    assert "Looks like: big shaggy dog" in a.message and a.subject == logic.BUILTIN_UNKNOWN
    assert plan(verdict("Rabbit"), YARD) == []
    assert plan(verdict("Rabbit", "low"), GARAGE)[0].title == "Possible Rabbit — Garage"
    (a,) = plan(verdict("Nothing", "low"), GARAGE)
    assert (a.title, a.kind) == ("Unsure motion — Garage", "motion")
    assert plan(verdict("Nothing", "medium"), YARD) == []
    # Unsure motion is never sure: how sure doesn't hold it back.
    assert plan(verdict("Nothing", "low"), GARAGE, [spec("motion", sure="high")])


def test_test_prefix():
    (a,) = plan(verdict("Raccoon"), YARD, test=True)
    assert a.title.startswith("TEST · ")


def test_pest_alert_says_pest_and_mentions_lights_only_when_they_ran():
    def pest(**kw):
        return plan(verdict("Skunk"), PORCH, [spec("pest", every=True)], pests={"skunk"}, **kw)

    (a,) = pest()
    assert a.title == "Pest: Skunk — Patio" and "Lights" not in a.message
    (a,) = pest(deterred=True)
    assert a.message == "9:05 PM · ●●● · Lights on"
    (a,) = plan(verdict("Nothing", "low"), GARAGE)
    assert a.message == "9:05 PM · Couldn't tell what"


def test_verdict_remembers_both_names():
    v = decide("Luna|high|blotchy|white|", "Ziggy|medium|uniform|black|", strict={"ziggy"})
    assert set(v.named) == {"luna", "ziggy"}


def test_unknown_animals_of_any_kind():
    assert logic.is_unknown("Unknown Dog") and logic.is_unknown("unknown cat")
    assert not logic.is_unknown("Unknown") and not logic.is_unknown("Milo")
    v = decide("Unknown Dog|medium|uniform|black|big shaggy dog", "Unknown Dog|medium|uniform|black|big shaggy dog")
    assert (v.animal, v.description) == ("Unknown Dog", "big shaggy dog")
    s = logic.summarize([("Unknown Dog", "Yard"), ("Unknown Cat", "Yard"), ("Unknown Dog", "Yard")], [])
    assert s.lines == ["1 Unknown Cat sighting", "2 Unknown Dog sightings"]


def test_prompt_names_the_unknown_kinds():
    text = logic.build_prompt(logic.DEFAULT_INSTRUCTIONS, location="Bins", animals=[], unknown_kinds=["dog"])
    assert "use 'Unknown Dog' ONLY" in text
    assert "{" not in text


def test_same_visit_window_follows_the_camera_cooldown():
    from datetime import datetime, timedelta

    now = datetime(2026, 10, 14, 22, 0)
    assert logic.same_visit(now - timedelta(minutes=31), now, 30)  # a 30-min cooldown: still the same visit
    assert not logic.same_visit(now - timedelta(minutes=41), now, 30)
    assert not logic.same_visit(None, now, 30)


def test_summary_marks_possible_wildlife():
    s = logic.summarize([("Raccoon", "Yard", True), ("Raccoon", "Yard", False), ("Opossum", "Bins", True)], ["Raccoon", "Opossum"])
    assert s.lines == ["Raccoon — 2 sightings (1 confirmed, 1 possible) (Yard)", "Opossum — 1 sighting (1 possible) (Bins)"]


def test_the_two_detector_pages_share_one_wording_file():
    """The Detector tab (Home Assistant) and the vision service's page import the same module;
    the vision service has its own copy, which must not drift."""
    from pathlib import Path

    root = Path(__file__).parent.parent
    shared = root / "custom_components" / "neighborhood_watch" / "frontend" / "neighborhood-watch-detector.js"
    assert shared.read_text(encoding="utf-8") == (root / "vision" / "detector-ui.js").read_text(encoding="utf-8")
