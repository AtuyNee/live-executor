"""Test skeleton persegi, habit, navigator refleks, pengaman pipa/RAM."""
import tempfile
import unittest
from pathlib import Path

from habit import HabitBook
from navigator import (LinkSignals, Navigator, Observation, PipeLock,
                       PipeOwnershipError, RamGuard, TokenBucket)
from perception import Frame
from playbook import UNKNOWN
from skeleton import (SkeletonError, migrate_atlas_v1, skeleton_from_dict)

FRAME = Frame(800, 360, bytes(800 * 360))


def make_skeleton():
    return skeleton_from_dict({
        "version": 2, "work_size": [800, 360],
        "screens": {
            "ak_loading": {"elements": [
                {"id": "start", "rect": [0.4, 0.88, 0.2, 0.1],
                 "tap": [0.5, 0.93], "function": "navigate", "risk": "safe",
                 "flow": {"expect": ["ak_main"], "timeout_ms": 15000}}]},
            "ak_main": {"elements": [
                {"id": "mail", "rect": [0.112, 0.02, 0.04, 0.1],
                 "tap": [0.132, 0.07], "function": "navigate", "risk": "safe",
                 "flow": {"expect": ["ak_mail"], "timeout_ms": 2500}},
                {"id": "headhunting", "rect": [0.89, 0.6, 0.1, 0.13],
                 "function": "view_only", "risk": "gated",
                 "flow": {"expect": ["ak_headhunting"]}}]},
            "ak_mail": {"elements": [
                {"id": "collect_all", "rect": [0.8, 0.85, 0.15, 0.1],
                 "function": "claim_free", "risk": "reversible",
                 "flow": {"expect": ["ak_reward_popup"]}},
                {"id": "back", "rect": [0.0, 0.0, 0.06, 0.1],
                 "function": "navigate", "risk": "safe",
                 "flow": {"expect": ["ak_main"]}}]},
            "ak_reward_popup": {"elements": [
                {"id": "confirm", "rect": [0.45, 0.8, 0.1, 0.1],
                 "function": "confirm", "risk": "safe",
                 "flow": {"expect": ["ak_mail"]}}]},
        },
        "unmapped_screens": ["ak_headhunting"],
    })


class TestSkeleton(unittest.TestCase):
    def test_route_safe_only(self):
        sk = make_skeleton()
        self.assertEqual(sk.plan_route("ak_main", "ak_mail"),
                         [("ak_main", "mail")])
        self.assertIsNone(sk.plan_route("ak_main", "ak_headhunting"))

    def test_gated_function_cannot_be_safe(self):
        with self.assertRaises(SkeletonError):
            skeleton_from_dict({"version": 2, "screens": {"s": {"elements": [
                {"id": "pull", "rect": [0, 0, 0.1, 0.1],
                 "function": "gacha", "risk": "safe"}]}}})

    def test_rect_out_of_bounds_and_unknown_expect(self):
        with self.assertRaises(SkeletonError):
            skeleton_from_dict({"version": 2, "screens": {"s": {"elements": [
                {"id": "a", "rect": [0.95, 0, 0.1, 0.1]}]}}})
        with self.assertRaises(SkeletonError):
            skeleton_from_dict({"version": 2, "screens": {"s": {"elements": [
                {"id": "a", "rect": [0, 0, 0.1, 0.1], "function": "navigate",
                 "risk": "safe", "flow": {"expect": ["tidak_ada"]}}]}}})

    def test_migration_deny_by_default(self):
        atlas = {"work_size": [800, 360], "states": {"ak_main": {
            "elements": {"mail": {"x": 0.132, "y": 0.07, "action": "tap",
                                  "to": "ak_mail"},
                         "store": {"x": 0.65, "y": 0.66,
                                   "action": "tap_view_only",
                                   "to": "ak_store"}},
            "forbidden": []},
            "ak_mail": {"elements": {}, "forbidden": []}}}
        sk = skeleton_from_dict(migrate_atlas_v1(atlas))
        self.assertEqual(sk.element("ak_main", "mail").risk, "forbidden")
        self.assertEqual(sk.element("ak_main", "store").risk, "gated")
        self.assertIsNone(sk.plan_route("ak_main", "ak_mail"))


class TestHabit(unittest.TestCase):
    def _book(self, n=25, ok=True, t0=0.0):
        book = HabitBook()
        for i in range(n):
            book.record("ak_main", "mail", "v1", ok=ok,
                        latency_ms=900, now=t0 + i)
        return book

    def test_promotion_and_gated_never(self):
        book = self._book()
        self.assertTrue(book.fast_path("ak_main", "mail", "v1",
                                       risk="safe", now=100))
        self.assertFalse(book.fast_path("ak_main", "mail", "v1",
                                        risk="gated", now=100))
        self.assertFalse(book.fast_path("ak_main", "mail", "v1",
                                        risk="forbidden", now=100))

    def test_fingerprint_change_resets(self):
        book = self._book()
        self.assertFalse(book.fast_path("ak_main", "mail", "v2",
                                        risk="safe", now=100))

    def test_fail_demotes(self):
        book = self._book()
        book.record("ak_main", "mail", "v1", ok=False, latency_ms=None,
                    now=50)
        self.assertFalse(book.fast_path("ak_main", "mail", "v1",
                                        risk="safe", now=100))

    def test_decay_candidates_not_risk(self):
        book = self._book()
        self.assertEqual(len(book.candidates(now=100)), 1)
        self.assertEqual(book.candidates(now=100 + 15 * 86400), [])
        self.assertIsNotNone(book.get("ak_main", "mail", "v1"))


class TestNavigator(unittest.TestCase):
    def setUp(self):
        self.sk = make_skeleton()
        self.taps = []

    def tap(self, x, y):
        self.taps.append((x, y))
        return 100.0

    def obs(self, state, captured=100.0, conf=1.0):
        return Observation(state, conf, FRAME, captured)

    def test_blind_means_no_input(self):
        nav = Navigator(self.sk, HabitBook())
        nav.set_reflex("ak_loading", "start")
        ev = nav.step(None, self.tap, now=100)
        self.assertEqual(ev.kind, "escalate")
        self.assertEqual(ev.detail["reason"], "blind_no_frame")
        self.assertEqual(self.taps, [])
        ev = nav.step(self.obs("ak_loading", captured=90), self.tap, now=100)
        self.assertEqual(ev.detail["reason"], "blind_no_frame")
        self.assertEqual(self.taps, [])

    def test_start_reflex_then_causal_verify(self):
        nav = Navigator(self.sk, HabitBook(), pipeline_latency_s=0.25)
        nav.set_reflex("ak_loading", "start")
        ev = nav.step(self.obs("ak_loading", captured=99.9), self.tap, now=100)
        self.assertEqual(ev.kind, "reflex")
        self.assertEqual(self.taps, [(0.5, 0.93)])
        # Frame tiba sebelum sent_at+L_pipa tidak boleh memverifikasi.
        ev = nav.step(self.obs("ak_main", captured=100.1), self.tap, now=100.1)
        self.assertEqual(ev.kind, "wait")
        # Tier fast: verifikasi cocok langsung lanjut, tanpa langkah
        # verifikasi terpisah; tidak ada rute/refleks lagi -> goal.
        ev = nav.step(self.obs("ak_main", captured=100.4), self.tap, now=100.4)
        self.assertEqual(ev.kind, "goal")
        self.assertEqual(ev.detail["state"], "ak_main")

    def test_route_mail_and_back_without_claude(self):
        nav = Navigator(self.sk, HabitBook(), pipeline_latency_s=0.1)
        nav.set_route([("ak_main", "mail"), ("ak_mail", "back")])
        self.assertEqual(nav.step(self.obs("ak_main", 99.9), self.tap,
                                  now=100).kind, "acted")
        # Fast tier: sampai ak_mail langsung tap back di step yang sama.
        self.tap = lambda x, y: (self.taps.append((x, y)), 100.5)[1]
        ev = nav.step(self.obs("ak_mail", 100.5), self.tap, now=100.5)
        self.assertEqual(ev.detail["element"], "back")
        ev = nav.step(self.obs("ak_main", 101.5), self.tap, now=101.5)
        self.assertEqual(ev.kind, "goal")
        self.assertEqual(nav.step(self.obs("ak_main", 102), self.tap,
                                  now=102).kind, "goal")
        self.assertEqual(len(self.taps), 2)

    def test_gated_escalates_no_tap(self):
        nav = Navigator(self.sk, HabitBook())
        nav.set_route([("ak_main", "headhunting")])
        ev = nav.step(self.obs("ak_main", 99.9), self.tap, now=100)
        self.assertEqual(ev.kind, "escalate")
        self.assertEqual(self.taps, [])

    def test_unknown_stabil_escalates_no_back(self):
        nav = Navigator(self.sk, HabitBook(), unknown_escalate_s=3)
        self.assertEqual(nav.step(self.obs(UNKNOWN, 99.9, 0), self.tap,
                                  now=100).kind, "wait")
        ev = nav.step(self.obs(UNKNOWN, 103.9, 0), self.tap, now=104)
        self.assertEqual(ev.kind, "escalate")
        self.assertEqual(self.taps, [])


class TestGuards(unittest.TestCase):
    def test_pipe_lock_single_owner(self):
        with tempfile.TemporaryDirectory() as d:
            with PipeLock("serial-1", d):
                with self.assertRaises(PipeOwnershipError):
                    PipeLock("serial-1", d).acquire()

    def test_token_bucket(self):
        bucket = TokenBucket(capacity=6)
        self.assertTrue(all(bucket.allow(0) for _ in range(6)))
        self.assertFalse(bucket.allow(0))
        self.assertTrue(bucket.allow(60))

    def test_link_static_not_blind(self):
        link = LinkSignals()
        link.packet(0, content_changed=True)
        link.packet(0.5, content_changed=False)
        self.assertTrue(link.link_alive(1.0))
        self.assertFalse(link.blind(1.0))
        self.assertTrue(link.blind(5.0))

    def test_ram_guard_native_game_normal(self):
        guard = RamGuard()
        self.assertIsNone(guard.check(mem_available_mb=1200,
                                      swap_free_mb=1766, game_alive=True,
                                      foreground_expected=True, now=0))
        self.assertIsNotNone(guard.check(mem_available_mb=1200,
                                         swap_free_mb=1766,
                                         game_alive=False,
                                         foreground_expected=True, now=1))
        guard2 = RamGuard()
        self.assertIsNone(guard2.check(mem_available_mb=250,
                                       swap_free_mb=100, game_alive=True,
                                       foreground_expected=True, now=0))
        self.assertIsNotNone(guard2.check(mem_available_mb=250,
                                          swap_free_mb=100, game_alive=True,
                                          foreground_expected=True, now=31))


if __name__ == "__main__":
    unittest.main()
