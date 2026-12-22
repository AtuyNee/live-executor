"""Tier risiko cepat + probe UIAutomator offline."""
import unittest

from habit import HabitBook
from navigator import Navigator, Observation, verification_mode
from perception import Frame
from playbook import UNKNOWN
from skeleton import Element, skeleton_from_dict
from uiautomator_probe import parse_uiautomator_xml

FRAME = Frame(800, 360, bytes(800 * 360))
XML = """<hierarchy rotation="0">
<node bounds="[0,0][720,1600]" clickable="false" class="android.widget.FrameLayout">
<node text="Beranda" bounds="[0,1400][180,1600]" clickable="true" class="android.widget.Button"/>
<node text="Kirim" bounds="[540,1400][720,1600]" clickable="true" class="android.widget.Button"/>
<node content-desc="Sponsored ad" bounds="[0,200][720,500]" clickable="true" class="android.view.View"/>
<node text="Sesuatu" bounds="[0,600][360,800]" clickable="true" class="android.view.View"/>
</node></hierarchy>"""
CANVAS = """<hierarchy><node bounds="[0,0][720,1600]" clickable="true"
class="android.view.SurfaceView"/></hierarchy>"""


class TestProbe(unittest.TestCase):
    def test_classification(self):
        r = parse_uiautomator_xml(XML, 720, 1600)
        by = {e.id: e for e in r.elements}
        self.assertEqual(by["beranda"].risk, "safe")
        self.assertEqual(by["kirim"].risk, "gated")
        self.assertEqual(by["sponsored_ad"].risk, "gated")
        # Berlabel, bukan gated/iklan/konfirmasi: navigasi menu normal
        # = safe (prinsip pengguna; label anak Settings 22 Des 2026).
        self.assertEqual(by["sesuatu"].risk, "safe")
        self.assertFalse(r.canvas_only)
        self.assertEqual([e.id for e in r.safe_candidates],
                         ["beranda", "sesuatu"])

    def test_canvas_only_no_safe(self):
        r = parse_uiautomator_xml(CANVAS, 720, 1600)
        self.assertTrue(r.canvas_only)
        self.assertEqual(r.safe_candidates, ())


class TestRiskTier(unittest.TestCase):
    def test_modes(self):
        nav_el = Element("m", (0, 0, .1, .1), function="navigate", risk="safe")
        rev = Element("c", (0, 0, .1, .1), function="claim_free",
                      risk="reversible")
        gated = Element("p", (0, 0, .1, .1), function="purchase",
                        risk="gated")
        ad = Element("x", (0, 0, .1, .1), function="dismiss", risk="safe",
                     info={"ad": True})
        self.assertEqual(verification_mode(nav_el), "fast")
        self.assertEqual(verification_mode(rev), "light")
        self.assertEqual(verification_mode(gated), "escalate")
        self.assertEqual(verification_mode(ad), "escalate")

    def test_unknown_structured_safe_once(self):
        sk = skeleton_from_dict({"version": 2, "screens": {"main": {
            "elements": []}}})
        nav = Navigator(sk, HabitBook())
        probe = parse_uiautomator_xml(XML, 720, 1600)
        taps = []
        obs = Observation(UNKNOWN, 0, FRAME, 100.0,
                          structured_candidates=probe.elements)
        ev = nav.step(obs, lambda x, y: taps.append((x, y)) or 100.0,
                      now=100)
        self.assertEqual(ev.detail["via"], "structured_safe")
        self.assertEqual(ev.detail["element"], "beranda")
        self.assertEqual(len(taps), 1)
        # Kandidat safe berikutnya boleh dicoba sekali; gated tidak
        # pernah dipilih, dan tidak ada kandidat yang diulang.
        ev = nav.step(obs, lambda x, y: taps.append((x, y)) or 101.0,
                      now=101)
        self.assertEqual(ev.detail["element"], "sesuatu")
        ev = nav.step(obs, lambda x, y: taps.append((x, y)) or 102.0,
                      now=102)
        self.assertEqual(ev.kind, "wait")
        self.assertEqual(len(taps), 2)


if __name__ == "__main__":
    unittest.main()
