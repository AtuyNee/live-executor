"""Profil streaming/cloud + verifikasi transisi berbasis frame.

Latar data real 22 Des 2026 (perangkat uji, Tailscale):
- tap ~440 ms, roundtrip input ~500 ms (dominan perintah `input` di
  device + jalur Tailscale; kanal persisten tidak lebih cepat);
- dump UIAutomator 3,6-4,1 detik -> hop terverifikasi dump ~4 detik.
Kesimpulan untuk aplikasi cloud/streaming (CloudMoon, GFN, game
canvas): UIAutomator hanya melihat permukaan canvas, dan dump XML
terlalu lambat untuk verifikasi. Jalur yang benar adalah frame
scrcpy latest-frame yang sudah terbukti (16,6 fps, pipe_lag p95
16,6 ms fase A) + klasifikasi ROI/CellGrid lokal.

Modul ini murni offline/logika; tidak menyentuh perangkat:

1. StreamTier adaptif: menu diam tidak butuh 30 fps/bitrate besar;
   transisi/loading butuh frame segar; jalur lambat menurunkan
   resolusi/bitrate sebelum menurunkan fps di bawah ambang mata.
2. ROI menu: klasifikasi/verifikasi hanya persegi jangkar (bilah
   atas/bawah, popup tengah), area dekoratif diabaikan DynamicMask.
3. FrameTransitionVerifier: diff CellGrid = pemicu "layar berubah",
   BUKAN bukti tujuan (aturan perception.py). Bukti = classifier
   ROI cocok dengan expect. Tanpa template expect, status jujur
   "changed_unverified", bukan verified.
4. Batch input aman: langkah fast berurutan yang expect-nya nyambung
   boleh diantrekan ke kanal persisten tanpa menunggu ack tiap tap,
   karena biaya dominan ~500 ms/aksi di device bersifat serial.
   Gated/forbidden/popup iklan memutus batch; batch berhenti di
   langkah pertama yang butuh verifikasi ringan.
5. LoadingWatcher: state tunggu sah + stagnasi diff = loading macet
   terdeteksi dari frame, bukan dari dump; tetap tanpa input tebakan.

Angka yang DIHARAPKAN (belum terbukti di HP): hop menu terverifikasi
frame ~0,5-0,9 detik (tap 440 ms + frame berikutnya + klasifikasi
ROI p50 25,7 ms) vs ~4 detik verifikasi dump. Batch 3 tap fast
menghemat waktu ack lokal saja, bukan 500 ms/aksi di device.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from perception import CellGrid, Classifier, DynamicMask, Frame
from playbook import UNKNOWN

# ROI relatif (x, y, w, h) persegi jangkar menu streaming.
MENU_ROIS = {
    "top_bar": (0.0, 0.0, 1.0, 0.14),
    "bottom_nav": (0.0, 0.84, 1.0, 0.16),
    "center_popup": (0.18, 0.28, 0.64, 0.44),
    "corner_close": (0.84, 0.0, 0.16, 0.14),
}


def cells_in_roi(grid: CellGrid, roi: tuple[float, float, float, float],
                 ) -> frozenset:
    """Indeks sel CellGrid yang pusatnya jatuh di ROI relatif."""
    x, y, w, h = roi
    out = set()
    for r in range(grid.rows):
        cy = (r + 0.5) / grid.rows
        if not (y <= cy < y + h):
            continue
        for c in range(grid.cols):
            cx = (c + 0.5) / grid.cols
            if x <= cx < x + w:
                out.add(r * grid.cols + c)
    return frozenset(out)


# ----------------------------------------------------------------------
# Tier stream adaptif

@dataclass(frozen=True)
class StreamTier:
    name: str
    max_long_side: int   # sisi panjang frame kerja (px)
    max_fps: int
    bitrate_bps: int
    analyze_fps: float   # fps klasifikasi lokal, bukan fps stream


TIERS = {
    # Menu diam: frame kecil + analisis jarang cukup; hemat tunnel.
    "menu_idle": StreamTier("menu_idle", 800, 15, 1_500_000, 3.0),
    # Transisi/loading: frame segar lebih penting dari ketajaman.
    "transition": StreamTier("transition", 800, 30, 2_500_000, 12.0),
    # Jalur lambat (pipe_lag/frame_age tinggi): turunkan bitrate dan
    # resolusi dulu, fps analisis tetap di atas ambang mata ~10.
    "constrained": StreamTier("constrained", 640, 20, 900_000, 10.0),
    # Popup/unknown: satu frame tajam untuk eskalasi, bukan stream deras.
    "inspect": StreamTier("inspect", 1080, 10, 3_000_000, 2.0),
}


def choose_tier(*, state_kind: str, pipe_lag_ms: float | None = None,
                frame_age_ms: float | None = None) -> StreamTier:
    """state_kind: menu|transition|loading|unknown|popup."""
    lag = max(pipe_lag_ms or 0.0, frame_age_ms or 0.0)
    if state_kind in ("unknown", "popup"):
        return TIERS["inspect"]
    if lag > 400:
        return TIERS["constrained"]
    if state_kind in ("transition", "loading"):
        return TIERS["transition"]
    return TIERS["menu_idle"]


# ----------------------------------------------------------------------
# Verifikasi transisi dari frame (pengganti dump XML per hop)

@dataclass
class TransitionVerdict:
    status: str  # pending|verified|changed_unverified|wait_loading|diverged
    state: str = UNKNOWN
    changed_cells: int = 0
    detail: dict = field(default_factory=dict)


class FrameTransitionVerifier:
    """Verifikasi expect dari latest-frame, bukan dump UIAutomator.

    Pakai: begin(frame_sebelum, sent_at, expect) sesudah tap, lalu
    feed(frame, captured_at) tiap frame baru. Kausalitas sama dengan
    Navigator: frame sebelum sent_at+pipeline_latency tidak membuktikan
    apa pun. Diff sel statis hanya pemicu; verified wajib classifier
    ROI cocok expect (atau wait-state -> wait_loading).
    """

    def __init__(self, classifier: Classifier | None = None, *,
                 grid: CellGrid | None = None,
                 mask: DynamicMask | None = None,
                 pipeline_latency_s: float = 0.35,
                 min_changed_cells: int = 4,
                 min_confidence: float = 0.6,
                 wait_states: frozenset = frozenset(),
                 known_states: frozenset = frozenset()):
        self.classifier = classifier
        self.grid = grid or CellGrid()
        self.mask = mask or DynamicMask(self.grid.cols * self.grid.rows)
        self.pipeline_latency_s = pipeline_latency_s
        self.min_changed_cells = min_changed_cells
        self.min_confidence = min_confidence
        self.wait_states = wait_states
        # known_states membatasi kandidat classifier; kosong = nilai
        # semua template (perlu agar layar menyimpang terdeteksi).
        self.known_states = known_states
        self._base_sig: tuple[float, ...] | None = None
        self._sent_at = 0.0
        self._expect: tuple[str, ...] = ()
        self._from_state = UNKNOWN

    def begin(self, frame_before: Frame, sent_at: float,
              expect: tuple[str, ...], from_state: str = UNKNOWN) -> None:
        self._base_sig = self.grid.signature(frame_before)
        self._sent_at = sent_at
        self._expect = tuple(expect)
        self._from_state = from_state

    def feed(self, frame: Frame, captured_at: float) -> TransitionVerdict:
        if self._base_sig is None:
            return TransitionVerdict("pending", detail={"reason": "no_begin"})
        if captured_at < self._sent_at + self.pipeline_latency_s:
            return TransitionVerdict("pending",
                                     detail={"reason": "frame pra-aksi"})
        diff = self.grid.diff(self._base_sig, self.grid.signature(frame))
        static = self.mask.static_changed(diff)
        changed = len(static)
        if self.classifier is not None:
            cands = (set(self._expect) | set(self.wait_states)
                     | set(self.known_states))
            if self._from_state != UNKNOWN:
                cands.add(self._from_state)
            if self.known_states:
                try:
                    cls = self.classifier.classify(frame, candidates=cands)
                except Exception:
                    cls = self.classifier.classify(frame)
            else:
                cls = self.classifier.classify(frame)
            if cls.state in self._expect \
                    and cls.confidence >= self.min_confidence:
                return TransitionVerdict(
                    "verified", cls.state, changed,
                    {"confidence": cls.confidence, "via": "frame_roi"})
            if cls.state in self.wait_states \
                    and cls.confidence >= self.min_confidence:
                return TransitionVerdict(
                    "wait_loading", cls.state, changed,
                    {"confidence": cls.confidence})
            if cls.state not in (UNKNOWN, self._from_state) \
                    and cls.confidence >= self.min_confidence:
                return TransitionVerdict(
                    "diverged", cls.state, changed,
                    {"expect": list(self._expect)})
        if changed >= self.min_changed_cells:
            # Layar berubah tetapi tujuan belum terbukti template.
            # Jujur: bukan verified, bukan alasan tap lagi.
            return TransitionVerdict(
                "changed_unverified", UNKNOWN, changed,
                {"expect": list(self._expect), "via": "cellgrid_diff"})
        return TransitionVerdict("pending", self._from_state, changed,
                                 {"reason": "belum berubah"})


# ----------------------------------------------------------------------
# Batch input aman + prediksi transisi

@dataclass(frozen=True)
class BatchStep:
    screen: str
    element_id: str
    mode: str                 # fast|light|escalate (navigator)
    expect: tuple[str, ...]


def plan_batches(steps: list[BatchStep], *, max_batch: int = 3,
                 ) -> list[list[BatchStep]]:
    """Kelompokkan langkah fast berurutan yang expect-nya nyambung.

    Langkah light/escalate selalu batch tunggal (verifikasi/eskalasi
    di antaranya). Batch tidak pernah melompati gated/popup iklan
    karena mode-nya escalate. Prediksi transisi: screen langkah
    berikutnya wajib ada di expect langkah sebelumnya, kalau tidak
    batch diputus (tunggu frame nyata).
    """
    if max_batch < 1:
        raise ValueError("max_batch wajib >= 1")
    batches: list[list[BatchStep]] = []
    cur: list[BatchStep] = []
    for step in steps:
        if step.mode != "fast":
            if cur:
                batches.append(cur); cur = []
            batches.append([step])
            continue
        if cur and (len(cur) >= max_batch
                    or step.screen not in cur[-1].expect):
            batches.append(cur); cur = []
        cur.append(step)
    if cur:
        batches.append(cur)
    return batches


def estimate_batch_ms(n_steps: int, *, device_input_ms: float = 440.0,
                      ack_wait_ms: float = 60.0) -> dict:
    """Perkiraan jujur: batch menghemat ack lokal, bukan biaya device.

    Data real: tap ~440 ms serial di device+Tailscale. Mengantrekan
    perintah ke kanal persisten menghilangkan tunggu ack antar tap
    (~60 ms dari selisih persisten vs spawn terukur), bukan 440 ms.
    """
    serial = n_steps * (device_input_ms + ack_wait_ms)
    batched = n_steps * device_input_ms + ack_wait_ms
    return {"serial_ms": round(serial, 1), "batched_ms": round(batched, 1),
            "saved_ms": round(serial - batched, 1)}


# ----------------------------------------------------------------------
# Loading watcher dari frame

class LoadingWatcher:
    """Deteksi loading sah vs macet dari stagnasi diff sel statis."""

    def __init__(self, *, grid: CellGrid | None = None,
                 stuck_after_s: float = 45.0,
                 timeout_s: float = 600.0):
        self.grid = grid or CellGrid()
        self.stuck_after_s = stuck_after_s
        self.timeout_s = timeout_s
        self._sig: tuple[float, ...] | None = None
        self._since: float | None = None
        self._last_change: float | None = None

    def feed(self, frame: Frame, now: float) -> str:
        """loading|loading_stuck|loading_timeout. Tanpa input apa pun."""
        if self._since is None:
            self._since = self._last_change = now
            self._sig = self.grid.signature(frame)
            return "loading"
        sig = self.grid.signature(frame)
        diff = self.grid.diff(self._sig, sig)
        if diff.changed:
            self._sig = sig
            self._last_change = now
        if now - self._since > self.timeout_s:
            return "loading_timeout"
        if now - (self._last_change or now) > self.stuck_after_s:
            return "loading_stuck"
        return "loading"

    def reset(self) -> None:
        self._sig = None
        self._since = self._last_change = None


class FrameObserver:
    """Latest-frame buffer -> Observation untuk Navigator/micro-playbook.

    Inilah pengganti dump XML per hop: observe() membaca frame
    terbaru scrcpy (buffer duck-typed: latest() -> sample dengan
    .frame/.captured_at), mengklasifikasi ROI dengan kandidat
    terbatas (state sekarang + expect + wait + popup dikenal), dan
    mengembalikan Observation. Frame lama tertimpa di buffer, tidak
    diantre. Buffer kosong -> None (Navigator: buta = berhenti).
    """

    def __init__(self, buffer, classifier: Classifier, *,
                 candidates: frozenset | None = None):
        self.buffer = buffer
        self.classifier = classifier
        self.candidates = candidates

    def __call__(self):
        from navigator import Observation  # hindari impor melingkar
        sample = self.buffer.latest()
        if sample is None:
            return None
        if self.candidates:
            try:
                cls = self.classifier.classify(
                    sample.frame, candidates=self.candidates)
            except Exception:
                cls = self.classifier.classify(sample.frame)
        else:
            cls = self.classifier.classify(sample.frame)
        return Observation(cls.state, cls.confidence, sample.frame,
                           sample.captured_at)
