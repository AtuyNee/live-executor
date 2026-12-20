"""Test offline android_live: atlas roundtrip + monitor event dedup."""
import tempfile
import unittest
from pathlib import Path

from android_live import Atlas, StateMonitor
from perception import Frame
from playbook import UNKNOWN


def make_frame(fill_top: int, fill_bottom: int, w=80, h=40) -> Frame:
    data = bytes([fill_top] * (w * h // 2) + [fill_bottom] * (w * h // 2))
    return Frame(w, h, data)


class AtlasTest(unittest.TestCase):
    def test_learn_save_load_classify(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "atlas.json"
            atlas = Atlas.load(path)
            atlas.learn("state_a", make_frame(200, 30),
                        {"top": [0, 0, 80, 20], "bottom": [0, 20, 80, 20]},
                        description="A", elements={"btn": {"x": 0.5, "y": 0.5}},
                        forbidden=["pull"])
            atlas.learn("state_b", make_frame(30, 200),
                        {"top": [0, 0, 80, 20], "bottom": [0, 20, 80, 20]})
            atlas.add_transition("state_a", "tap btn", "state_b", "uji")
            loaded = Atlas.load(path)
            self.assertEqual(sorted(loaded.states), ["state_a", "state_b"])
            self.assertEqual(loaded.states["state_a"]["forbidden"], ["pull"])
            self.assertEqual(loaded.states["state_a"]["transitions"][0]["to"],
                             "state_b")
            cls = loaded.classifier().classify(make_frame(198, 32))
            self.assertEqual(cls.state, "state_a")
            self.assertGreater(cls.confidence, 0.5)

    def test_unknown_frame(self):
        with tempfile.TemporaryDirectory() as td:
            atlas = Atlas.load(Path(td) / "a.json")
            atlas.learn("state_a", make_frame(200, 30),
                        {"top": [0, 0, 80, 20]})
            cls = atlas.classifier().classify(make_frame(100, 100))
            self.assertEqual(cls.state, UNKNOWN)


class MonitorTest(unittest.TestCase):
    def test_event_only_on_change_and_debounce(self):
        with tempfile.TemporaryDirectory() as td:
            atlas = Atlas.load(Path(td) / "a.json")
            atlas.learn("state_a", make_frame(200, 30),
                        {"top": [0, 0, 80, 20], "bottom": [0, 20, 80, 20]})
            atlas.learn("state_b", make_frame(30, 200),
                        {"top": [0, 0, 80, 20], "bottom": [0, 20, 80, 20]})
            mon = StateMonitor(atlas.classifier(), debounce_k=2)
            self.assertIsNone(mon.feed(make_frame(200, 30), seq=1))
            ev = mon.feed(make_frame(200, 30), seq=2)
            self.assertEqual(ev["to"], "state_a")
            self.assertIsNone(mon.feed(make_frame(200, 30), seq=3))
            self.assertIsNone(mon.feed(make_frame(200, 30), seq=3))  # seq sama
            self.assertIsNone(mon.feed(make_frame(30, 200), seq=4))
            ev = mon.feed(make_frame(30, 200), seq=5)
            self.assertEqual((ev["from"], ev["to"]), ("state_a", "state_b"))


if __name__ == "__main__":
    unittest.main()
