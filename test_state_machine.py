#!/usr/bin/env python3
"""Self-test for the pure litter-box state machine (no camera/model needed)."""
import unittest

from detector import LitterStateMachine, StateMachineConfig


def drive(machine, timeline):
    """timeline: list of (ts, cat, person, motion). Returns action names."""
    names = []
    events = {}
    for ts, cat, person, motion in timeline:
        for name, ev in machine.update(ts, cat, person, motion):
            names.append(name)
            events[name] = ev
    return names, events


def seconds(start, end, cat=True, person=False, motion=0.0, step=1.0):
    out, t = [], start
    while t <= end:
        out.append((t, cat, person, motion))
        t += step
    return out


class TestStateMachine(unittest.TestCase):
    def setUp(self):
        self.m = LitterStateMachine(StateMachineConfig())

    def test_short_pass_by_is_discarded(self):
        timeline = seconds(0, 5, cat=True) + seconds(6, 8, cat=False)
        names, _ = drive(self.m, timeline)
        self.assertEqual(names, ["candidate_started", "candidate_discarded"])
        self.assertEqual(self.m.state, "idle")

    def test_normal_visit_entry_and_exit(self):
        timeline = (seconds(0, 60, cat=True, motion=0.1)
                    + seconds(61, 130, cat=False))
        names, events = drive(self.m, timeline)
        self.assertIn("entry_confirmed", names)
        self.assertIn("exit_pending", names)
        self.assertIn("exit_confirmed", names)
        ev = events["exit_confirmed"]
        self.assertAlmostEqual(ev.duration_sec, 61, delta=2)
        self.assertFalse(ev.suspected_defecation)

    def test_long_visit_suspected_defecation_by_duration(self):
        timeline = (seconds(0, 150, cat=True, motion=0.1)
                    + seconds(151, 230, cat=False))
        _, events = drive(self.m, timeline)
        self.assertTrue(events["exit_confirmed"].suspected_defecation)

    def test_digging_suspected_defecation(self):
        timeline = (seconds(0, 60, cat=True, motion=0.9)
                    + seconds(61, 130, cat=False))
        _, events = drive(self.m, timeline)
        ev = events["exit_confirmed"]
        self.assertGreaterEqual(ev.digging_score, 0.55)
        self.assertTrue(ev.suspected_defecation)

    def test_return_within_merge_window_is_same_visit(self):
        timeline = (seconds(0, 40, cat=True, motion=0.1)
                    + seconds(41, 60, cat=False)      # exit pending at ~51
                    + seconds(61, 90, cat=True, motion=0.1)   # returns, merged
                    + seconds(91, 170, cat=False))
        names, events = drive(self.m, timeline)
        self.assertEqual(names.count("entry_confirmed"), 1)
        self.assertIn("resumed", names)
        self.assertEqual(events["exit_confirmed"].merged_returns, 1)

    def test_person_pauses_timers(self):
        # Cat present 5s, person cleans for 60s, cat still there 10 more sec:
        # entry must confirm only after 12s of unpaused cat time.
        timeline = (seconds(0, 5, cat=True)
                    + seconds(6, 65, cat=True, person=True)
                    + seconds(66, 80, cat=True))
        names, _ = drive(self.m, timeline)
        self.assertEqual(names, ["candidate_started", "entry_confirmed"])

    def test_person_only_never_creates_visit(self):
        timeline = seconds(0, 60, cat=False, person=True)
        names, _ = drive(self.m, timeline)
        self.assertEqual(names, [])

    def test_long_stay_alert_once(self):
        timeline = seconds(0, 600, cat=True, motion=0.1, step=5.0)
        names, _ = drive(self.m, timeline)
        self.assertEqual(names.count("long_stay"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
