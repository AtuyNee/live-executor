"""Probe label anak Settings + profil streaming/verifikasi frame."""
import unittest

from android_adapter import LatestFrameBuffer
from habit import HabitBook
from micro_playbook import MicroPlaybookRunner, parse_micro_plan
from perception import Classifier, Frame, StateTemplate
from skeleton import Element, Screen, Skeleton
from stream_profile import (BatchStep, FrameObserver,
                            FrameTransitionVerifier, LoadingWatcher,
                            MENU_ROIS, cells_in_roi, choose_tier,
                            estimate_batch_ms, plan_batches)
from perception import CellGrid
from uiautomator_probe import parse_uiautomator_xml

# Pola nyata Settings: baris clickable tanpa label, TextView anak
# berisi judul + ringkasan; tombol hapus clickable bersarang.
SETTINGS_XML = """<hierarchy rotation="0">
<node bounds="[0,0][720,1600]" clickable="false" class="android.widget.FrameLayout">
<node bounds="[0,100][720,300]" clickable="true" class="android.widget.LinearLayout">
<node text="Jaringan &amp; internet" bounds="[40,130][500,200]" clickable="false" class="android.widget.TextView"/>
<node text="Wi-Fi terhubung" bounds="[40,200][500,270]" clickable="false" class="android.widget.TextView"/>
</node>
<node bounds="[0,300][720,500]" clickable="true" class="android.widget.LinearLayout">
<node text="Baterai" bounds="[40,330][500,400]" clickable="false" class="android.widget.TextView"/>
<node text="82%" bounds="[40,400][500,470]" clickable="false" class="android.widget.TextView"/>
</node>
<node bounds="[0,500][720,700]" clickable="true" class="android.widget.LinearLayout">
<node text="Aplikasi" bounds="[40,530][500,600]" clickable="false" class="android.widget.TextView"/>
<node text="Hapus" bounds="[560,540][700,640]" clickable="true" class="android.widget.Button"/>
</node>
<node bounds="[0,700][720,900]" clickable="true" class="android.widget.LinearLayout">
<node text="Mode pesawat" bounds="[40,730][500,800]" clickable="false" class="android.widget.TextView"/>
<node bounds="[560,730][700,830]" clickable="true" checkable="true" class="android.widget.Switch"/>
</node>
<node bounds="[0,900][720,1100]" clickable="true" class="android.view.View"/>
</node></hierarchy>"""


def frame_with(blocks, w=160, h=90, base=20):
    data = bytearray([base]) * (w * h)
    for (x, y, bw, bh, val) in blocks:
        for yy in range(y, y + bh):
            for xx in range(x, x + bw):
                data[yy * w + xx] = val
    return Frame(w, h, bytes(data))


class TestSettingsProbe(unittest.TestCase):
    def test_child_labels_aggregated_to_clickable_parent(self):
        r = parse_uiautomator_xml(SETTINGS_XML, 720, 1600)
        by_label = {e.info["label"]: e for e in r.elements}
        net = by_label["Jaringan & internet Wi-Fi terhubung"]
        self.assertEqual(net.risk, "safe")
        self.assertEqual(net.function, "navigate")
        self.assertEqual(net.info["child_labels"],
                         ["Jaringan & internet", "Wi-Fi terhubung"])
        self.assertEqual(by_label["Baterai 82%"].risk, "safe")
        # Anak TextView terserap: tidak ada elemen info terpisah.
        self.assertNotIn("Jaringan & internet", by_label)
        self.assertGreaterEqual(len(r.safe_candidates), 3)

    def test_nested_clickable_not_contaminating_parent(self):
        r = parse_uiautomator_xml(SETTINGS_XML, 720, 1600)
        by_label = {e.info["label"]: e for e in r.elements}
        self.assertEqual(by_label["Aplikasi"].risk, "safe")
        self.assertEqual(by_label["Hapus"].risk, "gated")

    def test_toggle_and_unlabeled_reversible(self):
        r = parse_uiautomator_xml(SETTINGS_XML, 720, 1600)
        risks = sorted(e.risk for e in r.elements)
        # switch + baris mode pesawat berlabel safe? barisnya safe,
        # switch-nya reversible; tanpa label reversible.
        self.assertEqual(risks.count("reversible"), 2)
        self.assertEqual(risks.count("gated"), 1)


class TestFrameVerification(unittest.TestCase):
    def setUp(self):
        self.main = frame_with([(0, 0, 160, 12, 200), (10, 40, 40, 20, 90)])
        self.mail = frame_with([(0, 0, 160, 12, 60), (90, 40, 40, 20, 220)])
        self.loading = frame_with([(70, 40, 20, 20, 255)])
        rois = {"top": (0, 0, 160, 12), "body": (0, 30, 160, 40)}
        self.clf = Classifier([
            StateTemplate.from_frame("main", self.main, rois),
            StateTemplate.from_frame("mail", self.mail, rois),
            StateTemplate.from_frame("connecting", self.loading, rois),
        ])

    def test_verified_by_frame_roi_not_dump(self):
        v = FrameTransitionVerifier(self.clf, wait_states=frozenset(
            {"connecting"}))
        v.begin(self.main, sent_at=100.0, expect=("mail",),
                from_state="main")
        # Frame pra-aksi tidak membuktikan apa pun.
        self.assertEqual(v.feed(self.mail, 100.1).status, "pending")
        verdict = v.feed(self.mail, 100.6)
        self.assertEqual(verdict.status, "verified")
        self.assertEqual(verdict.state, "mail")
        self.assertEqual(verdict.detail["via"], "frame_roi")

    def test_wait_loading_and_diverged(self):
        v = FrameTransitionVerifier(self.clf, wait_states=frozenset(
            {"connecting"}))
        v.begin(self.main, 0.0, ("mail",), "main")
        self.assertEqual(v.feed(self.loading, 1.0).status, "wait_loading")
        v.begin(self.mail, 0.0, ("connecting",), "mail")
        self.assertEqual(v.feed(self.main, 1.0).status, "diverged")

    def test_diff_alone_is_not_verified(self):
        v = FrameTransitionVerifier(None)
        v.begin(self.main, 0.0, ("mail",), "main")
        verdict = v.feed(self.mail, 1.0)
        self.assertEqual(verdict.status, "changed_unverified")
        self.assertGreater(verdict.changed_cells, 0)
        self.assertEqual(v.feed(self.main, 1.0).status, "pending")

    def test_micro_playbook_via_latest_frame_observer(self):
        sk = Skeleton(screens={
            "main": Screen("main", {"mail": Element(
                "mail", (0.4, 0.4, 0.2, 0.2), function="navigate",
                risk="safe", flow={"expect": ["mail"]})}),
            "mail": Screen("mail", {"back": Element(
                "back", (0.0, 0.0, 0.1, 0.1), function="navigate",
                risk="safe", flow={"expect": ["main"]})}),
        })
        plan = parse_micro_plan({"goal": "mail lalu kembali", "steps": [
            {"screen": "main", "element": "mail"},
            {"screen": "mail", "element": "back"}]}, sk)
        buf = LatestFrameBuffer()
        buf.put(self.main, 100.0)
        observe = FrameObserver(buf, self.clf)
        taps = []
        clock = [100.0]

        def tap(x, y):
            taps.append((x, y))
            clock[0] += 0.5
            buf.put(self.mail if len(taps) == 1 else self.main, clock[0])
            return clock[0] - 0.44

        runner = MicroPlaybookRunner(sk, HabitBook())
        result = runner.run(plan, observe, tap, max_wall_s=10,
                            clock=lambda: clock[0],
                            sleep=lambda s: clock.__setitem__(
                                0, clock[0] + s))
        self.assertEqual(result.status, "goal")
        self.assertEqual(len(taps), 2)


class TestStreamProfile(unittest.TestCase):
    def test_tiers(self):
        self.assertEqual(choose_tier(state_kind="menu").name, "menu_idle")
        self.assertEqual(choose_tier(state_kind="loading").name,
                         "transition")
        self.assertEqual(choose_tier(state_kind="menu",
                                     pipe_lag_ms=600).name, "constrained")
        self.assertEqual(choose_tier(state_kind="popup").name, "inspect")
        # Jalur lambat: fps analisis tetap >= ambang mata.
        self.assertGreaterEqual(
            choose_tier(state_kind="menu", frame_age_ms=900).analyze_fps,
            10)

    def test_menu_roi_cells(self):
        grid = CellGrid()
        top = cells_in_roi(grid, MENU_ROIS["top_bar"])
        bottom = cells_in_roi(grid, MENU_ROIS["bottom_nav"])
        self.assertTrue(top and bottom and not (top & bottom))

    def test_batches_break_on_light_and_unpredicted(self):
        steps = [
            BatchStep("main", "mail", "fast", ("mail",)),
            BatchStep("mail", "back", "fast", ("main",)),
            BatchStep("main", "claim", "light", ("main",)),
            BatchStep("main", "shop", "fast", ("shop",)),
            BatchStep("other", "x", "fast", ("other",)),
            BatchStep("other", "buy", "escalate", ("other",)),
        ]
        batches = plan_batches(steps)
        self.assertEqual([len(b) for b in batches], [2, 1, 1, 1, 1])

    def test_batch_estimate_honest(self):
        est = estimate_batch_ms(3)
        self.assertEqual(est["saved_ms"], 120.0)
        self.assertGreater(est["batched_ms"], 1300)

    def test_loading_watcher(self):
        w = LoadingWatcher(stuck_after_s=10, timeout_s=100)
        f1 = frame_with([(70, 40, 20, 20, 255)])
        f2 = frame_with([(60, 40, 20, 20, 255)])
        self.assertEqual(w.feed(f1, 0), "loading")
        self.assertEqual(w.feed(f2, 5), "loading")       # berubah
        self.assertEqual(w.feed(f2, 20), "loading_stuck")  # stagnan
        self.assertEqual(w.feed(f2, 200), "loading_timeout")


if __name__ == "__main__":
    unittest.main()
