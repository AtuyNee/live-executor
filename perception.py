"""Perception deterministik tahap awal (stdlib saja).

Isi:
- Frame grayscale 8-bit (bytes row-major) + parser PNM biner (P6 RGB ->
  gray dengan luma BT.601 bilangan bulat, P5 gray). maxval > 255 ditolak.
- crop, downsample (rata-rata kotak; bila diperbesar = nearest).
- aHash / dHash (bilangan bulat N*N bit), jarak Hamming.
- diff_mean_abs antar frame berukuran sama.
- Sidik ROI: (mean, std, dHash).
- Classifier: tiap StateTemplate berisi beberapa pemeriksaan ROI dengan
  toleransi. Jarak ROI = max(|dmean|/mean_tol, max(0,|dstd|-std_deadband)/std_tol,
  hamming/hash_tol); dHash sidik ROI memakai zona mati hash_threshold=2
  agar sel seri tidak berbalik karena noise; dHash diabaikan bila ROI referensi datar (std <
  hash_min_std) karena bit dHash pada area datar hanya noise. Skor
  template = jarak ROI terburuk (semua ROI harus cocok). Cocok bila skor <= 1.
    * tidak ada yang cocok            -> unknown (confidence 0)
    * selisih skor terbaik vs runner-up < min_margin -> unknown (ambigu)
    * selain itu confidence = min(1 - skor_terbaik, min(1, margin/full_margin))
  ROI di luar frame (resolusi berubah) -> template itu tidak cocok.
- Debouncer: state baru baru dilaporkan setelah K klasifikasi berturut-turut
  sama; selama transisi melapor unknown (bukan state lama), confidence =
  minimum dari K terakhir.

Batas jujur: hanya cocok untuk layar yang tata letaknya tetap dan sudah
dipetakan dengan frame referensi. Tidak ada OCR, template matching
bergeser, atau toleransi skala/geser. Python murni: konversi RGB->gray dan
diff seluruh frame besar itu lambat (lihat README); kerjakan pada ROI.
"""
from __future__ import annotations

import math
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from playbook import UNKNOWN

Roi = tuple[int, int, int, int]  # (x, y, lebar, tinggi)


class PerceptionError(ValueError):
    pass


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    data: bytes

    def __post_init__(self) -> None:
        if not (isinstance(self.width, int) and isinstance(self.height, int)
                and self.width > 0 and self.height > 0):
            raise PerceptionError("lebar/tinggi wajib bilangan bulat > 0")
        data = bytes(self.data)
        if len(data) != self.width * self.height:
            raise PerceptionError(f"panjang data {len(data)} != {self.width}x{self.height}")
        object.__setattr__(self, "data", data)

    def pixel(self, x: int, y: int) -> int:
        return self.data[y * self.width + x]


# --------------------------------------------------------------------------
# Parsing

def rgb_to_gray(rgb: bytes) -> bytes:
    """Luma BT.601 bilangan bulat: (299R + 587G + 114B + 500) // 1000."""
    if len(rgb) % 3:
        raise PerceptionError("panjang data RGB bukan kelipatan 3")
    return bytes((299 * r + 587 * g + 114 * b + 500) // 1000
                 for r, g, b in zip(rgb[0::3], rgb[1::3], rgb[2::3]))


def _pnm_tokens(blob: bytes, n: int) -> tuple[list[bytes], int]:
    """Ambil n token header PNM (komentar # diabaikan); kembalikan posisi data."""
    toks: list[bytes] = []
    i, L = 0, len(blob)
    while len(toks) < n:
        while i < L and blob[i] in b" \t\r\n":
            i += 1
        if i < L and blob[i] == ord("#"):
            while i < L and blob[i] not in b"\r\n":
                i += 1
            continue
        if i >= L:
            raise PerceptionError("header PNM terpotong")
        j = i
        while j < L and blob[j] not in b" \t\r\n#":
            j += 1
        toks.append(blob[i:j])
        i = j
    if i >= L or blob[i] not in b" \t\r\n":
        raise PerceptionError("header PNM wajib diakhiri satu whitespace")
    return toks, i + 1


def parse_pnm(blob: bytes) -> Frame:
    """Parse PPM P6 (RGB -> gray) atau PGM P5. Data sisa di akhir ditolak."""
    if blob[:2] not in (b"P6", b"P5"):
        raise PerceptionError("hanya PNM biner P6/P5 yang didukung")
    toks, pos = _pnm_tokens(blob, 4)
    try:
        w, h, maxval = int(toks[1]), int(toks[2]), int(toks[3])
    except ValueError:
        raise PerceptionError("lebar/tinggi/maxval PNM bukan bilangan") from None
    if w <= 0 or h <= 0:
        raise PerceptionError("dimensi PNM wajib > 0")
    if not 0 < maxval <= 255:
        raise PerceptionError(f"maxval {maxval} tidak didukung (hanya 1..255, 8-bit)")
    ch = 3 if toks[0] == b"P6" else 1
    need = w * h * ch
    body = blob[pos:]
    if len(body) < need:
        raise PerceptionError(f"data piksel terpotong: {len(body)} < {need}")
    if len(body) > need:
        raise PerceptionError(f"data sisa {len(body) - need} byte setelah piksel")
    gray = rgb_to_gray(body) if ch == 3 else bytes(body)
    if maxval != 255:
        gray = bytes((v * 255 + maxval // 2) // maxval for v in gray)
    return Frame(w, h, gray)


def encode_ppm(frame: Frame) -> bytes:
    """Gray -> PPM P6 (R=G=B). Untuk fixture/test."""
    rgb = bytearray(len(frame.data) * 3)
    rgb[0::3] = rgb[1::3] = rgb[2::3] = frame.data
    return b"P6\n%d %d\n255\n" % (frame.width, frame.height) + bytes(rgb)


# --------------------------------------------------------------------------
# Operasi dasar

def crop(frame: Frame, roi: Roi) -> Frame:
    x, y, w, h = roi
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > frame.width or y + h > frame.height:
        raise PerceptionError(f"ROI {roi} di luar frame {frame.width}x{frame.height}")
    W, d = frame.width, frame.data
    return Frame(w, h, b"".join(d[(y + r) * W + x:(y + r) * W + x + w] for r in range(h)))


def _bounds(n_src: int, n_out: int) -> list[tuple[int, int]]:
    out = []
    for i in range(n_out):
        a = i * n_src // n_out
        out.append((a, max((i + 1) * n_src // n_out, a + 1)))
    return out


def downsample(frame: Frame, out_w: int, out_h: int) -> Frame:
    """Rata-rata kotak (dibulatkan) ke out_w x out_h."""
    if out_w <= 0 or out_h <= 0:
        raise PerceptionError("ukuran keluaran wajib > 0")
    W, d = frame.width, frame.data
    xb, yb = _bounds(W, out_w), _bounds(frame.height, out_h)
    out = bytearray(out_w * out_h)
    for oy, (y0, y1) in enumerate(yb):
        sums = [0] * out_w
        for y in range(y0, y1):
            row = y * W
            for ox, (x0, x1) in enumerate(xb):
                sums[ox] += sum(d[row + x0:row + x1])
        for ox, (x0, x1) in enumerate(xb):
            n = (y1 - y0) * (x1 - x0)
            out[oy * out_w + ox] = (sums[ox] + n // 2) // n
    return Frame(out_w, out_h, bytes(out))


def ahash(frame: Frame, size: int = 8) -> int:
    """Bit = piksel > rata-rata (downsample size x size), row-major, MSB dulu."""
    small = downsample(frame, size, size).data
    total, n = sum(small), len(small)
    h = 0
    for p in small:
        h = (h << 1) | (1 if p * n > total else 0)
    return h


def dhash(frame: Frame, size: int = 8, threshold: int = 0) -> int:
    """Bit = kiri - kanan > threshold (downsample (size+1) x size), row-major.
    threshold=0 = dHash standar. threshold>0 = zona mati: sel yang nilainya
    (hampir) seri tidak berbalik bit hanya karena noise pembulatan."""
    small = downsample(frame, size + 1, size).data
    w = size + 1
    h = 0
    for y in range(size):
        row = small[y * w:(y + 1) * w]
        for x in range(size):
            h = (h << 1) | (1 if row[x] - row[x + 1] > threshold else 0)
    return h


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def diff_mean_abs(a: Frame, b: Frame) -> float:
    """Rata-rata |a-b| per piksel, 0..255. Ukuran wajib sama."""
    if (a.width, a.height) != (b.width, b.height):
        raise PerceptionError("ukuran frame berbeda")
    return sum(abs(x - y) for x, y in zip(a.data, b.data)) / len(a.data)


def mean_std(frame: Frame) -> tuple[float, float]:
    counts = Counter(frame.data)
    n = len(frame.data)
    s = sum(v * c for v, c in counts.items())
    ss = sum(v * v * c for v, c in counts.items())
    mean = s / n
    return mean, math.sqrt(max(0.0, ss / n - mean * mean))


# --------------------------------------------------------------------------
# Sidik ROI & classifier

@dataclass(frozen=True)
class RoiSignature:
    mean: float
    std: float
    dhash: int
    hash_size: int = 8
    hash_threshold: int = 2


def roi_signature(frame: Frame, roi: Roi, hash_size: int = 8,
                  hash_threshold: int = 2) -> RoiSignature:
    sub = crop(frame, roi)
    m, s = mean_std(sub)
    return RoiSignature(m, s, dhash(sub, hash_size, hash_threshold), hash_size, hash_threshold)


@dataclass(frozen=True)
class RoiCheck:
    name: str
    roi: Roi
    ref: RoiSignature
    mean_tol: float = 12.0
    std_tol: float = 10.0
    hash_tol: float = 10.0
    hash_min_std: float = 4.0
    std_deadband: float = 3.0   # selisih std sekecil noise sensor diabaikan

    def __post_init__(self) -> None:
        if min(self.mean_tol, self.std_tol, self.hash_tol) <= 0 or self.std_deadband < 0:
            raise PerceptionError(f"ROI {self.name!r}: toleransi wajib > 0")

    def distance(self, frame: Frame) -> float:
        try:
            sig = roi_signature(frame, self.roi, self.ref.hash_size, self.ref.hash_threshold)
        except PerceptionError:
            return math.inf
        d = max(abs(sig.mean - self.ref.mean) / self.mean_tol,
                max(0.0, abs(sig.std - self.ref.std) - self.std_deadband) / self.std_tol)
        if self.ref.std >= self.hash_min_std:
            d = max(d, hamming(sig.dhash, self.ref.dhash) / self.hash_tol)
        return d


@dataclass(frozen=True)
class StateTemplate:
    state: str
    checks: tuple[RoiCheck, ...]

    def __post_init__(self) -> None:
        if not self.state or self.state == UNKNOWN:
            raise PerceptionError(f"nama state template tidak valid: {self.state!r}")
        if not self.checks:
            raise PerceptionError(f"template {self.state!r} wajib punya minimal satu ROI")

    @classmethod
    def from_frame(cls, state: str, frame: Frame, rois: Mapping[str, Roi],
                   **tolerances: float) -> "StateTemplate":
        """Pelajari sidik referensi dari satu frame contoh."""
        return cls(state, tuple(RoiCheck(name, roi, roi_signature(frame, roi), **tolerances)
                                for name, roi in rois.items()))

    def score(self, frame: Frame) -> float:
        return max(c.distance(frame) for c in self.checks)


@dataclass(frozen=True)
class Classification:
    state: str
    confidence: float
    reason: str
    scores: Mapping[str, float] = field(default_factory=dict)


class Classifier:
    def __init__(self, templates: Iterable[StateTemplate], *, min_margin: float = 0.5,
                 full_margin: float = 2.0):
        self.templates = tuple(templates)
        names = [t.state for t in self.templates]
        if not names:
            raise PerceptionError("classifier wajib punya minimal satu template")
        if len(set(names)) != len(names):
            raise PerceptionError("nama state template duplikat")
        if not 0 < min_margin <= full_margin:
            raise PerceptionError("wajib 0 < min_margin <= full_margin")
        self.min_margin, self.full_margin = float(min_margin), float(full_margin)

    def classify(self, frame: Frame,
                 candidates: Iterable[str] | None = None) -> Classification:
        """Klasifikasi; `candidates` membatasi template yang dinilai.

        Pembatasan kandidat memangkas biaya linear terhadap jumlah state
        (kritik Claude putaran 2), tetapi margin lalu hanya dihitung di
        antara kandidat. Pemanggil wajib menyertakan state sekarang +
        expect + popup dikenal; kandidat tunggal berarti tanpa pembanding,
        jadi hanya layak untuk verifikasi expect, bukan penemuan state.
        """
        templates = self.templates
        if candidates is not None:
            wanted = set(candidates)
            templates = tuple(t for t in templates if t.state in wanted)
            if not templates:
                raise PerceptionError("candidates tidak cocok dengan template mana pun")
        scores = {t.state: t.score(frame) for t in templates}
        ranked = sorted(scores.items(), key=lambda kv: kv[1])
        best_state, best = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else math.inf
        if best > 1.0:
            return Classification(UNKNOWN, 0.0,
                                  f"tidak cocok dengan template mana pun (terdekat "
                                  f"{best_state}={best:.2f})", scores)
        margin = second - best
        if margin < self.min_margin:
            return Classification(UNKNOWN, 0.0,
                                  f"ambigu: {best_state}={best:.2f} vs "
                                  f"{ranked[1][0]}={second:.2f} (margin {margin:.2f} < "
                                  f"{self.min_margin})", scores)
        conf = min(1.0 - best, min(1.0, margin / self.full_margin))
        return Classification(best_state, round(max(0.0, conf), 4),
                              f"cocok {best_state} skor {best:.2f}, margin "
                              f"{'inf' if math.isinf(margin) else f'{margin:.2f}'}", scores)


@dataclass(frozen=True)
class Debounced:
    state: str
    confidence: float
    streak: int


class Debouncer:
    """Laporkan state hanya setelah K klasifikasi berturut-turut sama."""

    def __init__(self, k: int):
        if not isinstance(k, int) or k < 1:
            raise PerceptionError("K wajib bilangan bulat >= 1")
        self.k = k
        self.reset()

    def reset(self) -> None:
        self._cand: str | None = None
        self._streak = 0
        self._confs: deque[float] = deque(maxlen=self.k)

    def feed(self, state: str, confidence: float = 1.0) -> Debounced:
        if state == UNKNOWN:
            self.reset()
            return Debounced(UNKNOWN, 0.0, 0)
        if state != self._cand:
            self._cand, self._streak = state, 0
            self._confs.clear()
        self._streak += 1
        self._confs.append(float(confidence))
        if self._streak >= self.k:
            return Debounced(state, min(self._confs), self._streak)
        return Debounced(UNKNOWN, 0.0, self._streak)


# --------------------------------------------------------------------------
# Diff sel + topeng dinamis (20 Des 2026)
#
# Persamaan byte persis (gray != prev_gray) tidak bermakna untuk stream
# H.264 lossy: layar diam pun berubah beberapa byte tiap frame. Pengganti:
# downsample kasar -> grid sel -> selisih rata-rata absolut per sel.
# Sel yang berubah saat layar dikenal dan tanpa input ditandai dinamis
# (dekoratif/animasi) dan diabaikan; perubahan di sel statis adalah
# pemicu klasifikasi ulang. Diff hanya pemicu, TIDAK PERNAH bukti untuk tap.

@dataclass(frozen=True)
class CellDiff:
    changed: frozenset  # indeks sel (row-major) yang melewati ambang
    max_delta: float
    mean_delta: float


class CellGrid:
    """Grid sel di atas frame yang di-downsample kasar."""

    def __init__(self, cols: int = 16, rows: int = 9,
                 sample_w: int = 80, sample_h: int = 36,
                 threshold: float = 8.0):
        if cols < 1 or rows < 1 or sample_w < cols or sample_h < rows:
            raise PerceptionError("grid/sampel tidak valid")
        if threshold <= 0:
            raise PerceptionError("ambang sel wajib > 0")
        self.cols, self.rows = cols, rows
        self.sample_w, self.sample_h = sample_w, sample_h
        self.threshold = float(threshold)

    def signature(self, frame: Frame) -> tuple[float, ...]:
        # Sampel jarang per sel (maks 4x4 titik), bukan downsample penuh:
        # downsample 800x360 Python murni terukur ~9,9 ms/frame, terlalu
        # mahal untuk pemicu diff. Titik sampel di dalam sel cukup untuk
        # merata-ratakan noise encoder pada skala sel.
        xb = _bounds(frame.width, self.cols)
        yb = _bounds(frame.height, self.rows)
        out = []
        for y0, y1 in yb:
            ys = [y0 + (y1 - y0) * k // 5 for k in (1, 2, 3, 4)] or [y0]
            for x0, x1 in xb:
                xs = [x0 + (x1 - x0) * k // 5 for k in (1, 2, 3, 4)] or [x0]
                total = 0
                for y in ys:
                    row = y * frame.width
                    for x in xs:
                        total += frame.data[row + x]
                out.append(total / (len(xs) * len(ys)))
        return tuple(out)

    def diff(self, a: tuple[float, ...], b: tuple[float, ...]) -> CellDiff:
        if len(a) != len(b) or len(a) != self.cols * self.rows:
            raise PerceptionError("signature grid tidak sebanding")
        deltas = [abs(x - y) for x, y in zip(a, b)]
        changed = frozenset(i for i, d in enumerate(deltas) if d > self.threshold)
        return CellDiff(changed, max(deltas), sum(deltas) / len(deltas))


class DynamicMask:
    """Sel dinamis (dekoratif/beranimasi) yang dipelajari saat layar diam.

    Hanya dipakai untuk MENGABAIKAN perubahan, tidak pernah untuk
    bertindak, jadi aman dipelajari otomatis. Kategori interaktif tetap
    dilabeli manusia/Muse dan dibuktikan lewat transisi.
    """

    def __init__(self, cells: int):
        if cells < 1:
            raise PerceptionError("jumlah sel wajib >= 1")
        self.cells = cells
        self.dynamic: set[int] = set()

    def learn(self, diff: CellDiff) -> None:
        self.dynamic |= set(diff.changed)

    def static_changed(self, diff: CellDiff) -> frozenset:
        return frozenset(i for i in diff.changed if i not in self.dynamic)

    def reset(self) -> None:
        self.dynamic.clear()


class TimeDebouncer:
    """Stabil = >=min_frames cocok, rentang waktu >=min_span_s, tanpa
    unknown di antaranya. Menggantikan debounce berbasis jumlah frame
    yang artinya berubah mengikuti fps analisis."""

    def __init__(self, min_frames: int = 2, min_span_s: float = 0.1):
        if min_frames < 1 or min_span_s < 0:
            raise PerceptionError("parameter debounce waktu tidak valid")
        self.min_frames, self.min_span_s = min_frames, float(min_span_s)
        self.reset()

    def reset(self) -> None:
        self._cand: str | None = None
        self._count = 0
        self._first_at = 0.0
        self._min_conf = 1.0

    def feed(self, state: str, confidence: float, now: float) -> Debounced:
        if state == UNKNOWN:
            self.reset()
            return Debounced(UNKNOWN, 0.0, 0)
        if state != self._cand:
            self._cand, self._count = state, 0
            self._first_at, self._min_conf = now, 1.0
        self._count += 1
        self._min_conf = min(self._min_conf, float(confidence))
        if (self._count >= self.min_frames
                and now - self._first_at >= self.min_span_s):
            return Debounced(state, self._min_conf, self._count)
        return Debounced(UNKNOWN, 0.0, self._count)
