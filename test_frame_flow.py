"""Test alur frame putaran 2: diff sel, topeng dinamis, debounce waktu,
klasifikasi kandidat terbatas. Offline, tanpa HP."""
import unittest

from perception import (CellGrid, Classifier, DynamicMask, Frame,
                        PerceptionError, StateTemplate, TimeDebouncer)
from playbook import UNKNOWN


def solid(w, h, v):
    return Frame(w, h, bytes([v]) * (w * h))


def block(w, h, base, x0, y0, x1, y1, v):
    data = bytearray([base]) * (w * h)
    for y in range(y0, y1):
        for x in range(x0, x1):
            data[y * w + x] = v
    return Frame(w, h, bytes(data))


class TestCellGrid(unittest.TestCase):
    def setUp(self):
        self.grid = CellGrid(cols=4, rows=2, sample_w=40, sample_h=20,
                             threshold=8.0)

    def test_noise_kecil_diabaikan(self):
        a = self.grid.signature(solid(80, 40, 100))
        b = self.grid.signature(solid(80, 40, 103))  # noise encoder +-3
        self.assertEqual(self.grid.diff(a, b).changed, frozenset())

    def test_perubahan_besar_terdeteksi_per_sel(self):
        a = self.grid.signature(solid(80, 40, 100))
        b = self.grid.signature(block(80, 40, 100, 60, 0, 80, 20, 220))
        changed = self.grid.diff(a, b).changed
        self.assertIn(3, changed)          # sel kanan-atas
        self.assertNotIn(0, changed)       # sel kiri-atas diam

    def test_signature_tidak_sebanding_ditolak(self):
        with self.assertRaises(PerceptionError):
            self.grid.diff((1.0,), (1.0, 2.0))


class TestDynamicMask(unittest.TestCase):
    def test_sel_dinamis_diabaikan_statis_tidak(self):
        grid = CellGrid(cols=4, rows=2, sample_w=40, sample_h=20)
        mask = DynamicMask(8)
        base = grid.signature(solid(80, 40, 100))
        anim = grid.signature(block(80, 40, 100, 0, 0, 20, 20, 220))
        mask.learn(grid.diff(base, anim))          # dekoratif kiri-atas
        anim_frame = block(80, 40, 100, 0, 0, 20, 20, 220)
        popup_frame = block(80, 40, 100, 60, 20, 80, 40, 220)
        merged = Frame(80, 40, bytes(
            max(x, y) for x, y in zip(anim_frame.data, popup_frame.data)))
        diff = grid.diff(base, grid.signature(merged))
        self.assertEqual(mask.static_changed(diff), frozenset({7}))


class TestTimeDebouncer(unittest.TestCase):
    def test_stabil_butuh_rentang_waktu(self):
        d = TimeDebouncer(min_frames=2, min_span_s=0.1)
        self.assertEqual(d.feed("ak_main", 0.9, 0.00).state, UNKNOWN)
        self.assertEqual(d.feed("ak_main", 0.9, 0.03).state, UNKNOWN)  # 30fps
        self.assertEqual(d.feed("ak_main", 0.8, 0.12).state, "ak_main")

    def test_unknown_mereset(self):
        d = TimeDebouncer(min_frames=2, min_span_s=0.1)
        d.feed("ak_main", 0.9, 0.0)
        d.feed(UNKNOWN, 0.0, 0.05)
        self.assertEqual(d.feed("ak_main", 0.9, 0.20).state, UNKNOWN)


class TestCandidates(unittest.TestCase):
    def setUp(self):
        f_main = block(80, 40, 30, 0, 0, 20, 20, 220)
        f_mail = block(80, 40, 30, 60, 20, 80, 40, 220)
        self.cls = Classifier([
            StateTemplate.from_frame("main", f_main, {"a": (0, 0, 20, 20)}),
            StateTemplate.from_frame("mail", f_mail, {"b": (60, 20, 20, 20)}),
        ])
        self.f_main = f_main

    def test_kandidat_membatasi_yang_dinilai(self):
        out = self.cls.classify(self.f_main, candidates=["main", "mail"])
        self.assertEqual(out.state, "main")
        self.assertEqual(set(out.scores), {"main", "mail"})

    def test_kandidat_tidak_dikenal_ditolak(self):
        with self.assertRaises(PerceptionError):
            self.cls.classify(self.f_main, candidates=["tidak_ada"])


if __name__ == "__main__":
    unittest.main()
