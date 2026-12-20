"""Regresi insiden fase B/C/D 20 Des 2026: force-stop tiap run."""
import pathlib
import unittest

from android_flow import (CONNECTING_TIMEOUT_S, UNKNOWN_STABLE_S,
                          FlowProfile, WaitPolicy, decide_entry)
from profiles import ak_bilibili as ak_profile
from habit import HabitBook
from navigator import Navigator, Observation
from perception import Frame
from skeleton import Skeleton

ROOT = pathlib.Path(__file__).resolve().parent


class EntryDecisionTest(unittest.TestCase):
    def test_resume_known_states_never_launch(self):
        for state in ("ak_loading", "ak_connecting", "ak_main",
                      "ak_announcement", "ak_mail"):
            d = decide_entry(observed_state=state, game_running=True,
                             foreground_is_game=True,
                             profile=ak_profile.FLOW)
            self.assertEqual(d.action, "resume", state)

    def test_running_game_unknown_state_waits_not_relaunch(self):
        d = decide_entry(observed_state="unknown", game_running=True,
                         foreground_is_game=True)
        self.assertEqual(d.action, "wait")

    def test_launch_only_when_not_running(self):
        d = decide_entry(observed_state="unknown_portrait",
                         game_running=False, foreground_is_game=False)
        self.assertEqual(d.action, "launch")

    def test_contradictory_evidence_escalates(self):
        d = decide_entry(observed_state=None, game_running=False,
                         foreground_is_game=True)
        self.assertEqual(d.action, "escalate")

    def test_no_force_stop_action_exists(self):
        for state in (None, "unknown", "ak_connecting", "ak_main"):
            for running in (True, False):
                d = decide_entry(observed_state=state,
                                 game_running=running,
                                 foreground_is_game=running,
                                 profile=ak_profile.FLOW)
                self.assertNotIn("force", d.action)


class WaitPolicyTest(unittest.TestCase):
    def policy(self):
        return WaitPolicy.from_profile(
            frozenset({"ak_main"}), ak_profile.FLOW)

    def test_connecting_waits_patiently_with_events(self):
        p = self.policy()
        self.assertEqual(p.feed("ak_connecting", 0.0), "wait")
        self.assertTrue(p.event_due)
        # >100 dtk seperti teramati: tetap wait, bukan escalate/restart
        self.assertEqual(p.feed("ak_connecting", 150.0), "wait")
        self.assertTrue(p.event_due)  # event berkala
        self.assertEqual(p.feed("ak_main", 180.0), "done")

    def test_connecting_timeout_escalates_without_input(self):
        p = self.policy()
        p.feed("ak_connecting", 0.0)
        self.assertEqual(
            p.feed("ak_connecting", CONNECTING_TIMEOUT_S + 1), "escalate")

    def test_unknown_stable_escalates_no_rerun(self):
        p = self.policy()
        self.assertEqual(p.feed("unknown", 0.0), "wait")
        self.assertEqual(p.feed("unknown", UNKNOWN_STABLE_S - 1), "wait")
        self.assertEqual(p.feed("unknown", UNKNOWN_STABLE_S), "escalate")

    def test_unknown_then_connecting_resets_unknown_clock(self):
        p = self.policy()
        p.feed("unknown", 0.0)
        p.feed("ak_connecting", 10.0)
        self.assertEqual(p.feed("unknown", 25.0), "wait")


class NavigatorWaitStateTest(unittest.TestCase):
    def nav(self):
        # Skeleton contoh minimal: test ini hanya soal state tunggu,
        # bukan isi skeleton aplikasi tertentu.
        sk = Skeleton(screens={})
        return Navigator(sk, HabitBook(),
                         wait_states=frozenset({"ak_connecting"}),
                         wait_timeout_s=600.0)

    def obs(self, state, t):
        return Observation(state=state, confidence=0.98,
                           frame=Frame(4, 4, bytes(16)), captured_at=t)

    def test_connecting_waits_without_tap(self):
        nav, taps = self.nav(), []
        ev = nav.step(self.obs("ak_connecting", 100.0),
                      lambda x, y: taps.append((x, y)) or 100.0, now=100.0)
        self.assertEqual(ev.kind, "wait")
        self.assertEqual(taps, [])
        ev = nav.step(self.obs("ak_connecting", 400.0),
                      lambda x, y: taps.append((x, y)) or 400.0, now=400.0)
        self.assertEqual(ev.kind, "wait")
        self.assertEqual(taps, [])

    def test_connecting_timeout_escalates_without_tap(self):
        nav, taps = self.nav(), []
        nav.step(self.obs("ak_connecting", 0.0), lambda x, y: 0.0, now=0.0)
        ev = nav.step(self.obs("ak_connecting", 601.0),
                      lambda x, y: taps.append((x, y)) or 601.0, now=601.0)
        self.assertEqual(ev.kind, "escalate")
        self.assertEqual(ev.detail["action_taken"], None)
        self.assertEqual(taps, [])


class FlowModuleRegressionTest(unittest.TestCase):
    def test_flow_module_has_no_force_stop_command(self):
        # Skrip sesi perangkat tidak disertakan di repo publik; yang
        # dijaga di sini: modul alur global sendiri tidak mengenal
        # perintah force-stop sama sekali.
        src = (ROOT / "android_flow.py").read_text()
        self.assertNotIn('"force-stop"', src)
        self.assertNotIn("'force-stop'", src)
        self.assertIn("def decide_entry", src)
        self.assertIn("class WaitPolicy", src)


if __name__ == "__main__":
    unittest.main()


class GlobalProfileTest(unittest.TestCase):
    def test_core_has_no_arknights_state_names(self):
        for name in ("android_flow.py", "navigator.py", "skeleton.py",
                     "perception.py"):
            src = (ROOT / name).read_text()
            self.assertNotIn('"ak_', src, name)
            self.assertNotIn("hypergryph", src, name)

    def test_other_profile_uses_same_flow(self):
        prof = FlowProfile(wait_states=frozenset({"app_connecting"}),
                           resume_states=frozenset({"app_main"}))
        d = decide_entry(observed_state="app_main", game_running=True,
                         foreground_is_game=True, profile=prof)
        self.assertEqual(d.action, "resume")
        p = WaitPolicy.from_profile(frozenset({"app_main"}), prof)
        self.assertEqual(p.feed("app_connecting", 0.0), "wait")
        self.assertEqual(p.feed("app_main", 10.0), "done")
