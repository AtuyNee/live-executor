"""Test offline AndroidAdapter: frame sintetis + runner palsu.

Tidak ada HP/ADB nyata yang disentuh. Yang dibuktikan: latest-frame,
debounce tanpa double-feed, frame basi/no-frame = unknown, allowlist
aksi, cek ulang state sebelum act, pemetaan koordinat, validasi config.
"""
import unittest

from android_adapter import (ActionSpec, AdbRunner, AndroidAdapter,
                             AndroidConfigError, LatestFrameBuffer)
from kernel import Action, FakeClock
from perception import Classifier, Frame, StateTemplate

W, H = 80, 120


def frame_with(block_x: int, value: int = 220, bg: int = 30) -> Frame:
    data = bytearray([bg]) * (W * H)
    for y in range(10, 30):
        for x in range(block_x, block_x + 20):
            data[y * W + x] = value
    return Frame(W, H, bytes(data))


HOME = frame_with(5)
SETTINGS = frame_with(50)
BLANK = Frame(W, H, bytes([30]) * (W * H))


def make_classifier() -> Classifier:
    roi = {"block": (0, 0, W, 40)}
    return Classifier([
        StateTemplate.from_frame("android_home", HOME, roi),
        StateTemplate.from_frame("settings_open", SETTINGS, roi),
    ], full_margin=1.0)


class FakeRunner:
    def __init__(self, code=0):
        self.calls = []
        self.code = code

    def run(self, argv):
        self.calls.append(argv)
        return self.code, "" if self.code == 0 else "gagal palsu"


def make_adapter(runner=None, clock=None, **kw):
    clock = clock or FakeClock()
    buf = LatestFrameBuffer()
    adapter = AndroidAdapter(
        classifier=make_classifier(), frames=buf,
        runner=runner or FakeRunner(),
        actions={
            "open_settings": ActionSpec("tap", x=0.5, y=0.25),
            "swipe_up": ActionSpec("swipe", x=0.5, y=0.8, x2=0.5, y2=0.3,
                                   duration_ms=250),
            "press_back": ActionSpec("key", keycode="KEYCODE_BACK"),
            "press_home": ActionSpec("key", keycode="KEYCODE_HOME"),
        },
        screen_size=(720, 1080), clock=clock, **kw)  # rasio = frame uji 80x120
    return adapter, buf, clock


class TestObserve(unittest.TestCase):
    def test_no_frame_unknown(self):
        adapter, _, _ = make_adapter()
        obs = adapter.observe()
        self.assertEqual(obs.state, "unknown")
        self.assertEqual(obs.facts["error"], "no_frame")
        self.assertEqual(obs.confidence, 0.0)

    def test_debounce_needs_two_distinct_frames(self):
        adapter, buf, clock = make_adapter()
        buf.put(HOME, clock.now())
        self.assertEqual(adapter.observe().state, "unknown")  # streak 1
        # Polling frame yang sama tidak boleh memalsukan streak.
        self.assertEqual(adapter.observe().state, "unknown")
        clock.advance(0.05)
        buf.put(HOME, clock.now())
        obs = adapter.observe()
        self.assertEqual(obs.state, "android_home")
        self.assertGreaterEqual(obs.confidence, 0.85)
        self.assertEqual(obs.captured_at, clock.now())

    def test_stale_frame_unknown_with_honest_timestamp(self):
        adapter, buf, clock = make_adapter(stale_after_s=0.5)
        t0 = clock.now()
        buf.put(HOME, t0)
        clock.advance(2.0)
        obs = adapter.observe()
        self.assertEqual(obs.state, "unknown")
        self.assertEqual(obs.facts["error"], "stale_frame")
        self.assertEqual(obs.captured_at, t0)  # tidak dipalsukan segar

    def test_unrecognized_screen_unknown(self):
        adapter, buf, clock = make_adapter()
        buf.put(BLANK, clock.now())
        clock.advance(0.05)
        buf.put(BLANK, clock.now())
        self.assertEqual(adapter.observe().state, "unknown")

    def test_buffer_rejects_time_travel_and_counts_dropped(self):
        buf = LatestFrameBuffer()
        buf.put(HOME, 10.0)
        with self.assertRaises(AndroidConfigError):
            buf.put(HOME, 9.0)
        first_seq = buf.latest().seq
        buf.put(SETTINGS, 10.1)
        self.assertGreater(buf.latest().seq, first_seq)
        self.assertEqual(buf.dropped, 0)  # frame pertama sempat dibaca
        buf.put(HOME, 10.15)
        buf.put(SETTINGS, 10.16)  # frame 10.15 tertimpa sebelum dibaca
        self.assertEqual(buf.dropped, 1)
        last_seq = buf.latest().seq
        buf.reset()
        self.assertIsNone(buf.latest())
        self.assertGreater(buf.put(HOME, 10.2).seq, last_seq)  # seq global, tidak mundur


class TestAct(unittest.TestCase):
    def _ready(self, runner=None):
        adapter, buf, clock = make_adapter(runner)
        buf.put(HOME, clock.now())
        self.assertEqual(adapter.observe().state, "unknown")  # streak 1
        clock.advance(0.05)
        buf.put(HOME, clock.now())
        self.assertEqual(adapter.observe().state, "android_home")
        return adapter, buf, clock

    def test_tap_argv_and_coordinate_mapping(self):
        runner = FakeRunner()
        adapter, _, _ = self._ready(runner)
        res = adapter.act(Action("open_settings", rule_state="android_home"))
        self.assertTrue(res.ok)
        # 0.5*719=360 (round), 0.25*1079=270
        self.assertEqual(runner.calls, [("tap", "360", "270")])

    def test_swipe_and_key_argv(self):
        runner = FakeRunner()
        adapter, buf, clock = self._ready(runner)
        self.assertTrue(adapter.act(
            Action("swipe_up", rule_state="android_home")).ok)
        # Sesudah aksi, streak debounce gugur: wajib observasi ulang
        # dua frame pasca-aksi sebelum aksi berikutnya boleh jalan.
        for _ in range(2):
            clock.advance(0.05)
            buf.put(HOME, clock.now())
            adapter.observe()
        self.assertTrue(adapter.act(
            Action("press_back", rule_state="android_home")).ok)
        self.assertEqual(runner.calls[0][0], "swipe")
        self.assertEqual(runner.calls[0][-1], "250")
        self.assertEqual(runner.calls[1], ("keyevent", "KEYCODE_BACK"))

    def test_unknown_action_never_reaches_runner(self):
        runner = FakeRunner()
        adapter, _, _ = self._ready(runner)
        res = adapter.act(Action("claim_reward", rule_state="android_home"))
        self.assertFalse(res.ok)
        self.assertEqual(runner.calls, [])

    def test_wrong_state_refused_without_effect(self):
        runner = FakeRunner()
        adapter, buf, clock = self._ready(runner)
        clock.advance(0.05)
        buf.put(SETTINGS, clock.now())  # layar berubah sebelum act
        res = adapter.act(Action("open_settings", rule_state="android_home"))
        self.assertFalse(res.ok)
        self.assertEqual(runner.calls, [])

    def test_stale_frame_refused_without_effect(self):
        runner = FakeRunner()
        adapter, _, clock = self._ready(runner)
        clock.advance(5.0)
        res = adapter.act(Action("open_settings", rule_state="android_home"))
        self.assertFalse(res.ok)
        self.assertEqual(runner.calls, [])

    def test_runner_failure_reported_not_ok(self):
        runner = FakeRunner(code=1)
        adapter, _, _ = self._ready(runner)
        res = adapter.act(Action("open_settings", rule_state="android_home"))
        self.assertFalse(res.ok)
        self.assertIn("gagal palsu", res.detail)


class TestConfigValidation(unittest.TestCase):
    def test_action_spec_validation(self):
        with self.assertRaises(AndroidConfigError):
            ActionSpec("tap", x=1.5, y=0.5)
        with self.assertRaises(AndroidConfigError):
            ActionSpec("key", keycode="KEYCODE_POWER")
        with self.assertRaises(AndroidConfigError):
            ActionSpec("text", x=0.5, y=0.5)
        with self.assertRaises(AndroidConfigError):
            ActionSpec("swipe", x=0.5, y=0.8, x2=0.5, y2=0.3, duration_ms=10)

    def test_adb_runner_validation(self):
        with self.assertRaises(AndroidConfigError):
            AdbRunner("adb", "192.0.2.1:5555")  # path relatif ditolak
        with self.assertRaises(AndroidConfigError):
            AdbRunner("/usr/bin/adb", "x; rm -rf /")  # serial injeksi ditolak
        AdbRunner("/usr/bin/adb", "192.0.2.1:5555")  # bentuk wireless sah

    def test_adapter_validation(self):
        with self.assertRaises(AndroidConfigError):
            make_adapter(stale_after_s=0)
        adapter, _, _ = make_adapter()
        self.assertEqual(adapter.capabilities(),
                         frozenset({"open_settings", "swipe_up",
                                    "press_back", "press_home"}))


class TestReviewRegressions(unittest.TestCase):
    """Regresi temuan review adversarial 20 Des 2026."""

    def test_empty_rule_state_refused(self):
        runner = FakeRunner()
        adapter, buf, clock = make_adapter(runner)
        buf.put(HOME, clock.now()); adapter.observe()
        clock.advance(0.05); buf.put(HOME, clock.now()); adapter.observe()
        self.assertFalse(adapter.act(Action("open_settings")).ok)
        self.assertEqual(runner.calls, [])

    def test_nonfinite_and_future_frame_rejected(self):
        buf = LatestFrameBuffer()
        for bad in (float("inf"), float("nan")):
            with self.assertRaises(AndroidConfigError):
                buf.put(HOME, bad)
        adapter, buf, clock = make_adapter()
        buf.put(HOME, clock.now() + 100)  # masa depan: bukan frame segar
        obs = adapter.observe()
        self.assertEqual(obs.state, "unknown")
        self.assertEqual(obs.facts["error"], "stale_frame")

    def test_reset_buffer_kills_debounce_streak(self):
        adapter, buf, clock = make_adapter()
        buf.put(HOME, clock.now()); adapter.observe()
        clock.advance(0.05); buf.put(HOME, clock.now())
        self.assertEqual(adapter.observe().state, "android_home")
        buf.reset()
        self.assertEqual(adapter.observe().state, "unknown")
        clock.advance(0.05); buf.put(HOME, clock.now())
        self.assertEqual(adapter.observe().state, "unknown")  # streak mulai lagi

    def test_pre_action_frame_not_fed_to_debounce(self):
        runner = FakeRunner()
        adapter, buf, clock = make_adapter(runner)
        buf.put(HOME, clock.now()); adapter.observe()
        clock.advance(0.05); buf.put(HOME, clock.now()); adapter.observe()
        self.assertTrue(adapter.act(
            Action("open_settings", rule_state="android_home")).ok)
        # Frame lama (captured sebelum sent_at) tidak membuktikan apa pun.
        obs = adapter.observe()
        self.assertEqual(obs.state, "unknown")
        self.assertEqual(obs.facts["error"], "pre_action_frame")

    def test_overlay_outside_roi_caught_by_reference_diff(self):
        runner = FakeRunner()
        adapter, buf, clock = make_adapter(
            runner, reference_frames={"android_home": HOME}, max_full_diff=10.0)
        overlay = bytearray(HOME.data)
        for y in range(60, 120):  # separuh bawah tertutup putih, ROI di atas
            for x in range(W):
                overlay[y * W + x] = 255
        frame = Frame(W, H, bytes(overlay))
        buf.put(frame, clock.now()); adapter.observe()
        clock.advance(0.05); buf.put(frame, clock.now())
        self.assertEqual(adapter.observe().state, "android_home")  # ROI lolos
        res = adapter.act(Action("open_settings", rule_state="android_home"))
        self.assertFalse(res.ok)  # tapi diff layar penuh menolak
        self.assertEqual(runner.calls, [])

    def test_close_enforced(self):
        runner = FakeRunner()
        adapter, buf, clock = make_adapter(runner)
        buf.put(HOME, clock.now()); adapter.observe()
        clock.advance(0.05); buf.put(HOME, clock.now()); adapter.observe()
        adapter.close()
        self.assertFalse(adapter.act(
            Action("open_settings", rule_state="android_home")).ok)
        self.assertEqual(adapter.observe().facts["error"], "closed")
        self.assertEqual(runner.calls, [])


class TestPlaybooks(unittest.TestCase):
    def test_supervised_test_playbooks_load(self):
        from playbook import load_playbook
        pb = load_playbook("playbooks/android-test.json", {"open_settings"})
        self.assertEqual(pb.goal, frozenset({"settings_open"}))
        pb = load_playbook("playbooks/android-test-back.json", {"press_back"})
        self.assertEqual(pb.goal, frozenset({"android_home"}))


if __name__ == "__main__":
    unittest.main()
