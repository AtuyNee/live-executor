"""Test perception deterministik dengan frame sintetis (tanpa layar nyata)."""
from __future__ import annotations

import math
import random
import unittest

from perception import (Classifier, Debouncer, Frame, PerceptionError, StateTemplate,
                        ahash, crop, dhash, diff_mean_abs, downsample, encode_ppm,
                        hamming, mean_std, parse_pnm, roi_signature)
from playbook import UNKNOWN

W, H = 160, 120
ROIS = {"header": (0, 0, 160, 20), "center": (30, 30, 100, 60), "button": (50, 95, 60, 20)}


# --------------------------------------------------------------------------
# Pembangun frame sintetis

def canvas(val: int) -> bytearray:
    return bytearray([val]) * (W * H)


def rect(buf: bytearray, x: int, y: int, w: int, h: int, val: int) -> None:
    for r in range(y, y + h):
        buf[r * W + x:r * W + x + w] = bytes([val]) * w


def stripes(buf: bytearray, x: int, y: int, w: int, h: int, a: int, b: int, period: int) -> None:
    for r in range(y, y + h):
        for c in range(x, x + w):
            buf[r * W + c] = a if ((c - x) // period) % 2 == 0 else b


def ramp(buf: bytearray, x: int, y: int, w: int, h: int, lo: int, hi: int) -> None:
    for r in range(y, y + h):
        for c in range(w):
            buf[r * W + x + c] = lo + (hi - lo) * c // max(1, w - 1)


def header(buf: bytearray) -> None:
    ramp(buf, 0, 0, 160, 20, 60, 140)


def home(**kw) -> Frame:
    b = canvas(30)
    header(b)
    stripes(b, 50, 95, 60, 20, 210, 120, 6)            # tombol berteks
    return finish(b, **kw)


def popup(**kw) -> Frame:
    b = canvas(15)
    header(b)
    rect(b, 30, 30, 100, 60, 235)
    stripes(b, 40, 50, 80, 12, 40, 235, 4)              # teks popup
    return finish(b, **kw)


def loading(**kw) -> Frame:
    b = canvas(30)
    header(b)
    ramp(b, 30, 55, 100, 10, 30, 250)                    # progress bar
    return finish(b, **kw)


def finish(b: bytearray, noise: int = 0, seed: int = 0, shift: int = 0) -> Frame:
    if noise or shift:
        rng = random.Random(seed)
        for i, v in enumerate(b):
            b[i] = min(255, max(0, v + shift + (rng.randint(-noise, noise) if noise else 0)))
    return Frame(W, H, bytes(b))


def classifier(**kw) -> Classifier:
    return Classifier([StateTemplate.from_frame("home", home(), ROIS),
                       StateTemplate.from_frame("popup_notice", popup(), ROIS),
                       StateTemplate.from_frame("loading", loading(), ROIS)], **kw)


# --------------------------------------------------------------------------

class TestPnm(unittest.TestCase):
    def test_p6_ke_gray_dengan_komentar(self):
        rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
        f = parse_pnm(b"P6\n# komentar\n2 2\n255\n" + rgb)
        self.assertEqual((f.width, f.height), (2, 2))
        self.assertEqual(list(f.data), [76, 150, 29, 255])

    def test_p5_dan_maxval_kecil(self):
        f = parse_pnm(b"P5 3 1 15\n" + bytes([0, 15, 7]))
        self.assertEqual(list(f.data), [0, 255, 119])

    def test_roundtrip_encode(self):
        f = home()
        self.assertEqual(parse_pnm(encode_ppm(f)), f)

    def test_tolak_cacat(self):
        bad = [b"P3\n1 1\n255\n0 0 0", b"P6\n1 1\n", b"P6\n2 2\n255\n" + b"\0" * 11,
               b"P6\n1 1\n255\n" + b"\0" * 4, b"P6\n1 1\n65535\n" + b"\0" * 6,
               b"P6\n0 1\n255\n", b"P6\nx 1\n255\n\0\0\0", b"P5\n1 1\n255", b""]
        for blob in bad:
            with self.subTest(blob=blob[:20]), self.assertRaises(PerceptionError):
                parse_pnm(blob)


class TestOperasi(unittest.TestCase):
    def test_frame_validasi(self):
        with self.assertRaises(PerceptionError):
            Frame(2, 2, b"\0\0\0")
        with self.assertRaises(PerceptionError):
            Frame(0, 1, b"")

    def test_crop(self):
        f = Frame(3, 3, bytes(range(9)))
        self.assertEqual(list(crop(f, (1, 1, 2, 2)).data), [4, 5, 7, 8])
        for roi in [(2, 2, 2, 1), (-1, 0, 1, 1), (0, 0, 0, 1)]:
            with self.subTest(roi=roi), self.assertRaises(PerceptionError):
                crop(f, roi)

    def test_downsample(self):
        f = Frame(4, 4, bytes([0, 2, 10, 10, 4, 6, 10, 11, 0, 0, 255, 255, 0, 1, 255, 255]))
        self.assertEqual(list(downsample(f, 2, 2).data), [3, 10, 0, 255])  # 10.25->10, 0.25->0
        self.assertEqual(downsample(f, 4, 4), f)
        up = downsample(Frame(2, 1, bytes([5, 9])), 4, 2)
        self.assertEqual(list(up.data), [5, 5, 9, 9, 5, 5, 9, 9])

    def test_ahash(self):
        b = bytearray(16 * 16)
        for r in range(16):
            b[r * 16 + 8:r * 16 + 16] = b"\xff" * 8
        h = ahash(Frame(16, 16, bytes(b)))
        self.assertEqual(h, int("00001111" * 8, 2))
        self.assertEqual(ahash(Frame(8, 8, b"\x80" * 64)), 0)

    def test_dhash_gradien(self):
        inc = Frame(9, 8, bytes(c * 20 for _ in range(8) for c in range(9)))
        dec = Frame(9, 8, bytes(200 - c * 20 for _ in range(8) for c in range(9)))
        self.assertEqual(dhash(inc), 0)
        self.assertEqual(dhash(dec), 2 ** 64 - 1)
        self.assertEqual(hamming(dhash(inc), dhash(dec)), 64)

    def test_hash_tahan_noise_dan_membedakan(self):
        a, b = dhash(home()), dhash(home(noise=4, seed=3))
        self.assertLessEqual(hamming(a, b), 4)
        self.assertGreater(hamming(ahash(home()), ahash(popup())), 8)

    def test_diff_mean_abs(self):
        f = home()
        self.assertEqual(diff_mean_abs(f, f), 0.0)
        g = Frame(2, 1, bytes([10, 20]))
        self.assertEqual(diff_mean_abs(g, Frame(2, 1, bytes([13, 10]))), 6.5)
        self.assertGreater(diff_mean_abs(home(), popup()), 20)
        with self.assertRaises(PerceptionError):
            diff_mean_abs(g, f)

    def test_mean_std_dan_sidik_roi(self):
        self.assertEqual(mean_std(Frame(4, 1, bytes([0, 0, 10, 10]))), (5.0, 5.0))
        s = roi_signature(home(), ROIS["button"])
        self.assertAlmostEqual(s.mean, 165.0, delta=8)
        self.assertGreater(s.std, 40)
        flat = roi_signature(Frame(10, 10, b"\x20" * 100), (0, 0, 10, 10))
        self.assertEqual((flat.mean, flat.std, flat.dhash), (32.0, 0.0, 0))


class TestClassifier(unittest.TestCase):
    def test_frame_bersih(self):
        c = classifier()
        for f, st in [(home(), "home"), (popup(), "popup_notice"), (loading(), "loading")]:
            r = c.classify(f)
            self.assertEqual(r.state, st, r.reason)
            self.assertGreaterEqual(r.confidence, 0.95)

    def test_frame_noise_banyak_seed(self):
        c = classifier()
        worst = 1.0
        for seed in range(15):
            for make, st in [(home, "home"), (popup, "popup_notice"), (loading, "loading")]:
                r = c.classify(make(noise=4, seed=seed))
                self.assertEqual(r.state, st, (seed, r.reason))
                worst = min(worst, r.confidence)
        self.assertGreaterEqual(worst, 0.85)   # lolos min_confidence default kernel

    def test_negatif_tidak_dikenal(self):
        c = classifier()
        rng = random.Random(7)
        negatives = {
            "noise acak": Frame(W, H, bytes(rng.randrange(256) for _ in range(W * H))),
            "abu-abu rata": Frame(W, H, b"\x80" * (W * H)),
            "home terbalik": Frame(W, H, bytes(255 - v for v in home().data)),
            "home tanpa tombol": loading_without_bar(),
        }
        for name, f in negatives.items():
            with self.subTest(name):
                r = c.classify(f)
                self.assertEqual(r.state, UNKNOWN, r.reason)
                self.assertEqual(r.confidence, 0.0)

    def test_satu_roi_tidak_cocok_berarti_unknown(self):
        b = bytearray(home().data)
        rect(b, 0, 0, 160, 20, 250)        # header berubah total, ROI lain tetap
        r = classifier().classify(Frame(W, H, bytes(b)))
        self.assertEqual(r.state, UNKNOWN)

    def test_ambigu_unknown(self):
        near = home(shift=3)
        c = Classifier([StateTemplate.from_frame("home", home(), ROIS),
                        StateTemplate.from_frame("home_lain", near, ROIS)])
        r = c.classify(home(shift=1))
        self.assertEqual(r.state, UNKNOWN)
        self.assertIn("ambigu", r.reason)

    def test_confidence_turun_bila_runner_up_dekat(self):
        c = Classifier([StateTemplate.from_frame("home", home(), ROIS),
                        StateTemplate.from_frame("home_redup", home(shift=10), ROIS)])
        r = c.classify(home())
        self.assertEqual(r.state, "home")
        self.assertLess(r.confidence, 0.85)    # akan jadi low_confidence di kernel
        self.assertGreater(r.confidence, 0.0)

    def test_pergeseran_kecerahan_besar_unknown(self):
        r = classifier().classify(home(shift=30))
        self.assertEqual(r.state, UNKNOWN)     # batas jujur: tidak invarian kecerahan

    def test_resolusi_berubah_unknown_bukan_exception(self):
        r = classifier().classify(Frame(80, 60, b"\x10" * 4800))
        self.assertEqual(r.state, UNKNOWN)
        self.assertTrue(all(math.isinf(v) for v in r.scores.values()))

    def test_validasi(self):
        t = StateTemplate.from_frame("home", home(), ROIS)
        with self.assertRaises(PerceptionError):
            Classifier([t, t])
        with self.assertRaises(PerceptionError):
            StateTemplate.from_frame(UNKNOWN, home(), ROIS)
        with self.assertRaises(PerceptionError):
            StateTemplate("x", ())
        with self.assertRaises(PerceptionError):
            Classifier([t], min_margin=0)
        with self.assertRaises(PerceptionError):
            Classifier([])


def loading_without_bar() -> Frame:
    b = canvas(30)
    header(b)
    return Frame(W, H, bytes(b))


class TestDebouncer(unittest.TestCase):
    def test_stabil_setelah_k(self):
        d = Debouncer(3)
        out = [d.feed(s).state for s in ["a", "a", "a", "b", "b", "b", "b"]]
        self.assertEqual(out, [UNKNOWN, UNKNOWN, "a", UNKNOWN, UNKNOWN, "b", "b"])

    def test_kedip_tidak_pernah_stabil(self):
        d = Debouncer(2)
        self.assertTrue(all(d.feed(s).state == UNKNOWN for s in "abababab"))

    def test_unknown_mereset(self):
        d = Debouncer(2)
        d.feed("a")
        self.assertEqual(d.feed(UNKNOWN).state, UNKNOWN)
        self.assertEqual(d.feed("a").state, UNKNOWN)
        self.assertEqual(d.feed("a").state, "a")

    def test_confidence_minimum_k_terakhir(self):
        d = Debouncer(3)
        for c in (0.9, 0.95):
            d.feed("a", c)
        self.assertEqual(d.feed("a", 1.0).confidence, 0.9)
        self.assertEqual(d.feed("a", 1.0).confidence, 0.95)

    def test_k_satu_dan_validasi(self):
        self.assertEqual(Debouncer(1).feed("a", 0.7).state, "a")
        for k in (0, -1, 1.5):
            with self.assertRaises(PerceptionError):
                Debouncer(k)

    def test_integrasi_classifier_debounce(self):
        c, d = classifier(), Debouncer(3)
        frames = [home(noise=3, seed=i) for i in range(4)] + \
                 [popup(noise=3, seed=10 + i) for i in range(4)]
        out = []
        for f in frames:
            r = c.classify(f)
            out.append(d.feed(r.state, r.confidence).state)
        self.assertEqual(out, [UNKNOWN, UNKNOWN, "home", "home",
                               UNKNOWN, UNKNOWN, "popup_notice", "popup_notice"])


if __name__ == "__main__":
    unittest.main()
