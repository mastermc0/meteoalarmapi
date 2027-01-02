"""AlertTracker: the cases come from MeteoAlarm's feeds on 30 Dec 2026 to 1 Jan 2027"""
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from meteoalarmapi import AlertTracker, awareness_level
from meteoalarmapi import meteoalert as core


def at(text):
    """"31 14:00" in December 2026 (UTC), as the feed writes it"""
    day, _, time = text.partition(" ")
    return f"2026-12-{day}T{time}:00+00:00"


def alert(identifier, start="31 10:00", end="31 18:00", level=2, sent="30 08:00", **fields):
    return {"identifier": identifier, "message_type": "Alert", "references": None,
            "event": "Wind warning", "awareness_type": "1; Wind",
            "awareness_level": f"{level}; colour; severity", "sent": at(sent),
            "onset": at(start), "expires": at(end), **fields}


def refers_to(*identifiers):
    return {"message_type": "Update", "references": " ".join(
        f"the weather service,{i},2026-12-30T08:00:00+00:00" for i in identifiers)}


class TestAwarenessLevel(unittest.TestCase):

    def test_awareness_level(self):
        for text, level in (("1; green; Minor", 1), ("2; yellow; Moderate", 2),
                            (" 3; Orange; Severe", 3), ("4", 4),
                            ("", None), ("orange", None), (None, None)):
            with self.subTest(text=text):
                self.assertEqual(awareness_level({"awareness_level": text}), level)

    def test_not_from_the_severity(self):
        """Yellow warnings are often sent with a Minor severity"""
        self.assertIsNone(awareness_level({"severity": "Minor"}))
        self.assertIsNone(awareness_level({}))


class TestAlertTracker(unittest.TestCase):

    def setUp(self):
        self.now("30 12:00")

    def now(self, text):
        patcher = patch.object(core, "_utcnow", lambda: datetime.fromisoformat(
            at(text)).astimezone(timezone.utc))
        patcher.start()
        self.addCleanup(patcher.stop)

    def changes(self, before, after):
        tracker = AlertTracker()
        self.assertEqual(tracker.update(before), [])
        return [(change.type, change.alert["identifier"],
                 change.previous and change.previous["identifier"])
                for change in tracker.update(after)]

    def test_first_update_is_the_baseline(self):
        tracker = AlertTracker()
        self.assertIsNone(tracker.known)
        self.assertEqual(tracker.update([alert("a")]), [])
        self.assertEqual(tracker.known, [alert("a")])
        self.assertEqual(tracker.update([alert("a")]), [])

    def test_no_alerts_is_a_baseline_too(self):
        self.assertEqual(self.changes([], [alert("a")]), [("issued", "a", None)])

    def test_carries_on_from_stored_alerts(self):
        tracker = AlertTracker()
        tracker.update([alert("a")])
        restored = AlertTracker(json.loads(json.dumps(tracker.known)))
        changes = restored.update([alert("a"), alert("b", awareness_type="3; Thunderstorm")])
        self.assertEqual([(c.type, c.alert["identifier"]) for c in changes], [("issued", "b")])

    def test_minor_severity_without_a_level_is_a_warning(self):
        new = alert("a", awareness_level=None, severity="Minor")
        self.assertEqual(self.changes([], [new]), [("issued", "a", None)])

    def test_linked_update(self):
        new = alert("b", level=3, **refers_to("a"))
        self.assertEqual(self.changes([alert("a")], [new]), [("updated", "b", "a")])

    def test_linked_update_of_several_sent_together(self):
        """Spain's updates list them in any order, so the most alike is the previous one"""
        yellow = alert("y", "31 10:00", "31 12:00", level=2)
        orange = alert("o", "31 12:00", "31 23:00", level=3)
        for order in (("y", "o"), ("o", "y")):
            with self.subTest(order=order):
                same = alert("b", "31 12:00", "31 23:00", level=3, **refers_to(*order))
                self.assertEqual(self.changes([yellow, orange], [same]), [])
                red = alert("b", "31 12:00", "31 23:00", level=4, **refers_to(*order))
                self.assertEqual(self.changes([yellow, orange], [red]), [("updated", "b", "o")])

    def test_linked_update_may_change_the_hazard_and_times(self):
        new = alert("b", "31 20:00", "31 23:00", awareness_type="2; snow-ice", **refers_to("a"))
        self.assertEqual(self.changes([alert("a")], [new]), [("updated", "b", "a")])

    def test_update_that_lists_every_version(self):
        old = [alert("a", sent="30 08:00"), alert("b", "31 12:00", sent="30 09:00")]
        new = alert("c", "31 13:00", **refers_to("a", "b"))
        self.assertEqual(self.changes(old, [new]), [("updated", "c", "b")])

    def test_update_to_an_unseen_alert_is_new(self):
        # Germany, 31 Dec: it replaced one sent and replaced between checks
        self.assertEqual(self.changes([], [alert("b", **refers_to("a"))]), [("issued", "b", None)])

    def test_unchanged_update_is_not_reported(self):
        new = alert("b", description="Reworded", **refers_to("a"))
        self.assertEqual(self.changes([alert("a")], [new]), [])

    def test_start_moved_within_the_past_is_not_a_change(self):
        self.now("31 12:00")
        self.assertEqual(self.changes([alert("a")], [alert("b", "31 11:00")]), [])

    def test_unlinked_update(self):
        # Slovakia, 30 Dec: one vanished and another with a new end appeared
        self.assertEqual(self.changes([alert("a", "31 04:00", "31 20:00")],
                                      [alert("b", "31 04:00", "31 19:00")]),
                         [("updated", "b", "a")])

    def test_all_clear_with_a_new_alert_is_an_update(self):
        # France and Croatia
        clear = alert("clear", **{**refers_to("a"), "responseType": "AllClear"})
        self.assertEqual(self.changes([alert("a")], [clear, alert("b", level=3)]),
                         [("updated", "b", "a")])
        self.assertEqual(self.changes([alert("a")], [clear]), [("ended", "a", None)])

    def test_messages_that_end_a_warning(self):
        for fields in ({"message_type": "Cancel"}, {"awareness_level": "1; green; Minor"},
                       {"end": "30 12:04", "sent": "30 11:59"}):
            with self.subTest(fields):
                end = alert("end", **{**refers_to("a"), **fields})
                self.assertEqual(self.changes([alert("a")], [end]), [("ended", "a", None)])

    def test_separate_warning_beside_a_listed_one(self):
        # Germany issues gusts and gales at once
        gale = alert("b", "31 12:00", "31 16:00", level=3, event="Gale warning")
        self.assertEqual(self.changes([alert("a")], [alert("a"), gale]), [("issued", "b", None)])

    def test_another_hazard_or_time_is_not_an_update(self):
        for new in (alert("b", awareness_type="2; snow-ice"), alert("b", "31 18:00", "31 23:00")):
            with self.subTest(new):
                self.assertEqual(self.changes([alert("a")], [new]),
                                 [("ended", "a", None), ("issued", "b", None)])

    def test_linked_replacement_is_not_matched_again(self):
        new = [alert("b", level=3, **refers_to("a")), alert("c", "31 12:00")]
        self.assertEqual(self.changes([alert("a")], new),
                         [("updated", "b", "a"), ("issued", "c", None)])

    def test_one_split_into_two(self):
        new = [alert("b", "31 10:00", "31 12:00"), alert("c", "31 12:00", "31 18:00")]
        self.assertEqual(self.changes([alert("a")], new),
                         [("issued", "b", None), ("updated", "c", "a")])

    def test_two_merged_into_one(self):
        # Germany, 1 Jan: nothing ended, since the new one goes on
        old = [alert("a", "31 10:00", "31 14:00"), alert("b", "31 14:00", "31 16:00")]
        self.assertEqual(self.changes(old, [alert("c")]), [("updated", "c", "a")])

    def test_most_alike_are_paired(self):
        old = [alert("a", event="Gale warning", level=3), alert("b")]
        new = [alert("c", "31 11:00"), alert("d", "31 11:00", event="Gale warning", level=3)]
        self.assertEqual(self.changes(old, new), [("updated", "c", "b"), ("updated", "d", "a")])

    def test_copy_of_a_listed_alert(self):
        # Bosnia and Herzegovina keeps the old one beside its repeat; Ireland
        # sent one twice
        copy = alert("b", sent="30 11:00")
        tracker = AlertTracker()
        tracker.update([alert("a")])
        self.assertEqual(tracker.update([alert("a"), copy]), [])
        self.assertEqual(tracker.update([copy]), [])
        self.assertEqual([c.type for c in tracker.update([])], ["ended"])
        self.assertEqual(self.changes([], [alert("a"), alert("b")]), [("issued", "a", None)])

    def test_within_a_listed_alert(self):
        inner = {"start": "31 12:00", "end": "31 16:00"}
        for name, new, expected in (
                ("later batch", alert("b", sent="30 11:00", **inner), []),
                ("same batch", alert("b", sent="30 08:00", **inner), [("issued", "b", None)]),
                ("higher level", alert("b", sent="30 11:00", level=3, **inner),
                 [("issued", "b", None)]),
                ("longer", alert("b", "31 12:00", "31 20:00", sent="30 11:00"),
                 [("issued", "b", None)])):
            with self.subTest(name):
                self.assertEqual(self.changes([alert("a")], [alert("a"), new]), expected)

    def test_expired_while_still_listed(self):
        tracker = AlertTracker()
        tracker.update([alert("a")])
        self.now("31 18:00")
        self.assertEqual([c.type for c in tracker.update([alert("a")])], ["ended"])
        self.assertEqual(tracker.update([alert("a")]), [])

    def test_expired_alert_is_not_updated(self):
        tracker = AlertTracker()
        tracker.update([alert("a")])
        self.now("31 18:05")
        changes = tracker.update([alert("b", "31 17:00", "31 22:00")])
        self.assertEqual([c.type for c in changes], ["ended", "issued"])

    def test_alerts_without_times_level_or_type(self):
        bare = {"identifier": "a", "event": "Wind", "severity": "Severe"}
        self.assertEqual(self.changes([bare], [{**bare, "identifier": "b"}]), [])
        self.assertEqual(self.changes([bare], [{**bare, "identifier": "b", "severity": "Extreme"}]),
                         [("updated", "b", "a")])
        self.assertEqual(self.changes([], [{"event": "Wind"}]), [])


if __name__ == "__main__":
    unittest.main()
