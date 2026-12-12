"""The alert list on its own: what can be stored, who gets what, and the move from the
settings of before 0.43 (what alerted and rang where still does)."""
from __future__ import annotations

import pytest

from custom_components.neighborhood_watch import alertlist, logic

PEOPLE = ["ann", "bo"]
LUNA = {"name": "Luna", "slug": "luna", "alert_at": ["*"], "critical_at": []}
MILO = {"name": "Milo", "slug": "milo", "alert_at": ["*"], "critical_at": []}


def rows(alerts):
    return [(a["what"], a["where"], a["ring"], a["sure"], a["every"]) for a in alerts]


def test_clean_keeps_what_makes_sense():
    made = alertlist.clean(
        {"what": ["Species:Cat", "raccoon", "raccoon"], "where": ["yard", "gone"], "ring": 1, "sure": "high",
         "except": ["Luna "], "only": ["bo", "nobody"]},
        ["garage", "yard"], PEOPLE,
    )
    assert made["id"] and made["what"] == ["species:cat", "raccoon"] and made["where"] == ["yard"]
    assert (made["ring"], made["sure"], made["every"], made["except"], made["only"]) == (True, "high", False, ["luna"], ["bo"])
    # "Anything" and "all cameras" swallow the rest; an id given is kept.
    made = alertlist.clean({"id": "abc", "what": ["pets", "*"], "where": ["yard", "*"]}, ["yard"], PEOPLE)
    assert (made["id"], made["what"], made["where"], made["sure"], made["only"]) == ("abc", ["*"], ["*"], "medium", [])


@pytest.mark.parametrize(
    ("alert", "says"),
    [
        ({"what": [], "where": ["*"]}, "what the alert is for"),
        ({"what": ["pets"], "where": ["gone"]}, "at least one camera"),
        ({"what": ["pets"], "where": ["*"], "sure": "very"}, "How sure"),
    ],
)
def test_clean_says_what_is_wrong(alert, says):
    with pytest.raises(ValueError, match=says):
        alertlist.clean(alert, ["yard"], PEOPLE)


def test_who_gets_an_alert():
    everyone = {"id": "a", "only": []}
    only_bo = {"id": "b", "only": ["bo"]}
    assert alertlist.gets(everyone, "ann", {}) and alertlist.gets(only_bo, "bo", {})
    assert not alertlist.gets(only_bo, "ann", {})
    assert not alertlist.gets(everyone, "ann", {"a": ["ann"]}) and alertlist.gets(everyone, "bo", {"a": ["ann"]})


def test_labels():
    names = {"animal:luna": "Luna", "raccoon": "Raccoon"}
    assert alertlist.label({"what": ["species:cat"]}, names) == "Any cat"
    assert alertlist.label({"what": ["animal:luna", "raccoon", "pest"]}, names) == "Luna, Raccoon, Pests"
    assert alertlist.label({"what": ["animal:old_cat"]}, names) == "Old Cat"  # removed since
    assert alertlist.label({"what": ["*"]}, names) == "Anything at all"


def test_a_fresh_setup_starts_with_the_usual_alerts():
    alerts, off = alertlist.from_legacy({}, [], {}, {}, PEOPLE)
    assert rows(alerts) == [
        (["pets"], ["*"], False, "medium", False),
        (["pest"], ["*"], False, "medium", True),
        (["unknown"], ["*"], False, "medium", False),
        (["other"], ["*"], False, "medium", False),
    ] and off == {}  # unsure motion: none until you add one


def test_older_animals_keep_where_they_alerted_and_rang():
    luna = {**LUNA, "critical_at": ["garage"]}  # rang at the garage
    milo = {**MILO, "alert_at": ["yard"]}  # alerted only in the yard, with Alerts switched off
    alerts, off = alertlist.from_legacy(
        {"min_confidence": "high"}, [luna, milo], {"animal:milo": False}, {"animal:luna": True}, PEOPLE
    )
    assert rows(alerts)[:3] == [
        (["animal:luna"], ["*"], False, "high", False),
        (["animal:milo"], ["yard"], False, "high", False),
        (["animal:luna"], ["garage"], True, "low", False),  # critical alerts ignored how sure
    ]
    assert off == {alerts[1]["id"]: PEOPLE}  # Milo's is kept, off for everyone


def test_older_critical_switches():
    # A critical switch that was on with no cameras picked rang wherever it alerted.
    alerts, off = alertlist.from_legacy({}, [LUNA, MILO], {}, {"animal:milo": True, "builtin:unknown": True}, PEOPLE)
    assert (["animal:milo"], ["*"], True, "low", False) in rows(alerts)
    assert (["unknown"], ["*"], True, "low", False) in rows(alerts) and off == {}
    # Cameras picked but the switch off: the ringing alert is there, off for everyone.
    alerts, off = alertlist.from_legacy({"pest_critical_at": ["garage"]}, [], {}, {}, PEOPLE)
    ringing = next(a for a in alerts if a["ring"])
    assert (ringing["what"], ringing["where"], ringing["every"]) == (["pest"], ["garage"], True)
    assert off == {ringing["id"]: PEOPLE}


def test_an_older_camera_that_rang_for_anything():
    options = {"cameras": {"c1": {"slug": "garage", "critical_except": ["Luna"]}, "c2": {"slug": "yard"}}}
    alerts, _ = alertlist.from_legacy(options, [LUNA], {}, {"camera:garage": True}, PEOPLE)
    anything = [a for a in alerts if a["what"] == ["*"]]
    assert [(a["where"], a["ring"], a["sure"], a["except"]) for a in anything] == [(["garage"], True, "low", ["luna"])]


def test_the_converted_alerts_decide_as_the_old_rules_did():
    options = {"cameras": {"c1": {"slug": "garage", "critical_except": ["luna"]}}, "other_alert_at": ["garage"]}
    alerts, off = alertlist.from_legacy(options, [LUNA, MILO], {"animal:milo": False}, {"camera:garage": True}, PEOPLE)
    specs = [alertlist.spec(a) for a in alerts if alertlist.gets(a, "ann", off)]
    animals = {n.lower(): logic.Named(n, slug=n.lower(), species="cat") for n in ("Luna", "Milo")}

    def urgency(animal, slug, confidence="high"):
        v = logic.Verdict(animal, confidence, "na", "", "", "", "", (animal.lower(),))
        sent = logic.plan_alerts(v, logic.CameraRule(slug, slug.title()), animals, specs, (), "9 PM")
        return sent[0].urgency if sent else None

    assert urgency("Luna", "yard") == "normal" and urgency("Luna", "garage") == "normal"  # left out of the garage
    assert urgency("Milo", "yard") is None and urgency("Milo", "garage") == "critical"  # off, but the garage rings
    assert urgency("Fox", "yard") is None and urgency("Fox", "garage", "low") == "critical"
    assert urgency("Nothing", "garage", "low") == "critical" and urgency("Nothing", "garage", "high") is None


def test_an_alert_can_have_a_time_window_and_days():
    made = alertlist.clean(
        {"what": ["pets"], "where": ["*"], "start": "22:00", "end": "06:00:00", "days": [4, 0, 4]}, ["yard"], PEOPLE
    )
    assert (made["start"], made["end"], made["days"]) == ("22:00:00", "06:00:00", [0, 4])
    always = alertlist.clean({"what": ["pets"], "where": ["*"], "days": [0, 1, 2, 3, 4, 5, 6]}, ["yard"], PEOPLE)
    assert (always["start"], always["end"], always["days"]) == (None, None, [])  # every day is stored as none
    for bad in ({"start": "22:00"}, {"start": "22:00", "end": "22:00"}, {"start": "late", "end": "06:00"}, {"days": [7]}, {"days": ["x"]}):
        with pytest.raises(ValueError):
            alertlist.clean({"what": ["pets"], "where": ["*"], **bad}, ["yard"], PEOPLE)


def test_when_an_alert_is_on():
    from datetime import datetime

    monday_night, tuesday_early, tuesday_noon = datetime(2026, 1, 5, 23, 0), datetime(2026, 1, 6, 1, 0), datetime(2026, 1, 6, 12, 0)
    assert monday_night.weekday() == 0
    nights = {"start": "22:00:00", "end": "06:00:00", "days": [0]}  # Monday nights
    assert alertlist.active(nights, monday_night)
    assert alertlist.active(nights, tuesday_early)  # still Monday's window
    assert not alertlist.active(nights, tuesday_noon)
    assert not alertlist.active({**nights, "days": [1]}, tuesday_early)  # Tuesday's starts at 22:00
    assert alertlist.active({"days": [1]}, tuesday_noon) and not alertlist.active({"days": [0]}, tuesday_noon)
    assert alertlist.active({}, tuesday_noon)  # an alert from before schedules: always
    assert not alertlist.active({"start": "09:00:00", "end": "11:00:00"}, tuesday_noon)
