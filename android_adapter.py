"""Adapter Android offline-first (tahap 5, persiapan 20 Des 2026).

Logika adapter ini terbukti terhadap frame sintetis dan runner perintah
palsu (test_android_adapter.py). Jalur perangkat nyata yang terbukti
(20 Des 2026, sesi terawasi) adalah pipa scrcpy_stream.py +
android_flow.py + navigator.py dengan profil aplikasi terpisah; modul
ini adalah lapisan adapter kernel untuk sumber frame yang sama.

Desain:
- Frame masuk lewat LatestFrameBuffer (thread-safe, hanya frame terbaru
  yang disimpan; frame lama dibuang, bukan diantrekan). Produsen frame
  (nanti: pipa ffmpeg dari stream H.264 layar utama) memanggil put()
  dengan captured_at jam monotonik saat frame diterima/didekode.
  captured_at TIDAK pernah dipalsukan segar: frame basi dilaporkan
  unknown(stale_frame) dengan captured_at aslinya, kernel yang
  mengeskalasi `stale`.
- Klasifikasi memakai perception.Classifier (template ROI) +
  Debouncer. Frame yang sama (seq sama) tidak pernah di-feed dua kali
  ke debouncer, jadi polling cepat tidak bisa memalsukan streak.
- Aksi adalah allowlist bernama di kode (tap/swipe/key dengan koordinat
  ternormalisasi 0..1). Klien/playbook hanya menyebut nama aksi.
  Keyevent dibatasi BACK/HOME pada tahap ini.
- act() memeriksa ulang frame terbaru tepat sebelum mengirim: frame
  harus ada, segar (<= stale_after_s), terklasifikasi == rule_state
  dengan confidence >= min_act_confidence. Bila tidak, aksi ditolak
  TANPA memanggil runner. Ini pendekatan terdekat ke atomisitas
  cek+aksi adapter browser; race sisa (layar berubah setelah cek,
  sebelum tap sampai) tidak bisa dihilangkan lewat ADB dan dicatat
  sebagai batas jujur.
- Perintah ADB dibangun sebagai argv tetap tanpa shell lokal:
  [adb, -s, serial, shell, input, tap|swipe|keyevent, ...]. Catatan:
  `adb shell` menggabungkan argumen menjadi string untuk sh di HP,
  jadi setiap token wajib cocok ^[A-Z0-9_]+$ (angka/keycode allowlist
  saja) dan itu ditegakkan di AdbRunner.run. Serial divalidasi ketat;
  adb_path wajib absolut.
- sent_at = jam setelah runner kembali (konservatif untuk kausalitas
  kernel: bukti transisi wajib captured_at >= sent_at).
- facts tidak memuat isi layar/teks; hanya metadata frame dan skor
  klasifikasi. OCR belum dipasang (tesseract tidak ada di VM saat
  persiapan ini); template ROI adalah jalur pertama.

Batas tegas tahap ini: hanya testing terawasi,
layar utama tanpa virtual screen/display baru, bukan daily, tanpa
klaim/pull/beli/refill/upgrade/ubah factory/Protocol Space. Adapter
ini sendiri tidak tahu game apa pun; playbook dan allowlist aksi yang
menentukan apa yang boleh disentuh.
"""
from __future__ import annotations

import itertools
import math
import re
import subprocess
import threading
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol

from bridge_policy import check_action
from kernel import Action, ActResult, Observation, RealClock
from perception import Classifier, Debouncer, Frame, diff_mean_abs
from playbook import UNKNOWN

# Keyevent yang boleh pada tahap testing pertama. Menambah key = ubah
# kode yang di-review, bukan konfigurasi runtime.
ALLOWED_KEYCODES = frozenset({"KEYCODE_BACK", "KEYCODE_HOME"})

_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")
_TOKEN_RE = re.compile(r"^[A-Z0-9_]+$")
_FRAME_SEQ = itertools.count(1)
_ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class AndroidConfigError(ValueError):
    pass


@dataclass(frozen=True)
class FrameSample:
    frame: Frame
    captured_at: float
    seq: int


class LatestFrameBuffer:
    """Hanya frame terbaru; produsen menimpa, konsumen membaca snapshot.

    put() menolak frame yang captured_at-nya mundur dari frame terakhir
    (stream restart harus membuat buffer baru / reset() eksplisit),
    supaya urutan waktu tidak pernah berbohong ke kernel.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sample: FrameSample | None = None
        self._dropped = 0
        self._read_seq = 0

    def put(self, frame: Frame, captured_at: float) -> FrameSample:
        if isinstance(captured_at, bool) or not isinstance(captured_at, (int, float)) \
                or not math.isfinite(captured_at):
            raise AndroidConfigError("captured_at wajib bilangan finite (jam monotonik)")
        with self._lock:
            if self._sample is not None and captured_at < self._sample.captured_at:
                raise AndroidConfigError(
                    "captured_at frame mundur; reset buffer bila stream restart")
            if self._sample is not None and self._sample.seq > self._read_seq:
                self._dropped += 1  # tertimpa sebelum pernah dibaca
            self._sample = FrameSample(frame, float(captured_at), next(_FRAME_SEQ))
            return self._sample

    def latest(self) -> FrameSample | None:
        with self._lock:
            if self._sample is not None:
                self._read_seq = max(self._read_seq, self._sample.seq)
            return self._sample

    def reset(self) -> None:
        with self._lock:
            self._sample = None
            # seq TIDAK di-reset: nomor urut frame tidak boleh mundur.

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped


@dataclass(frozen=True)
class ActionSpec:
    """Satu aksi allowlist. Koordinat ternormalisasi terhadap layar."""

    kind: str  # "tap" | "swipe" | "key"
    x: float = 0.0
    y: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    duration_ms: int = 300
    keycode: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ("tap", "swipe", "key"):
            raise AndroidConfigError(f"kind aksi tidak dikenal: {self.kind!r}")
        for name in ("x", "y", "x2", "y2"):
            v = getattr(self, name)
            if isinstance(v, bool) or not (isinstance(v, (int, float))
                                           and math.isfinite(v) and 0.0 <= float(v) <= 1.0):
                raise AndroidConfigError(f"koordinat {name} wajib 0..1, dapat {v!r}")
        if self.kind == "key" and self.keycode not in ALLOWED_KEYCODES:
            raise AndroidConfigError(
                f"keycode {self.keycode!r} di luar allowlist {sorted(ALLOWED_KEYCODES)}")
        if self.kind == "swipe" and (isinstance(self.duration_ms, bool)
                                      or not isinstance(self.duration_ms, int)
                                      or not (50 <= self.duration_ms <= 2000)):
            raise AndroidConfigError("duration_ms swipe wajib 50..2000")

    def argv_tail(self, width: int, height: int) -> tuple[str, ...]:
        """Argumen sesudah `shell input` untuk ukuran layar piksel ini."""
        def px(v: float, total: int) -> str:
            return str(min(total - 1, max(0, round(v * (total - 1)))))
        if self.kind == "tap":
            return ("tap", px(self.x, width), px(self.y, height))
        if self.kind == "swipe":
            return ("swipe", px(self.x, width), px(self.y, height),
                    px(self.x2, width), px(self.y2, height),
                    str(self.duration_ms))
        return ("keyevent", self.keycode)


class CommandRunner(Protocol):
    """Jalankan argv tetap; kembalikan (exit_code, detail_ringkas)."""
    def run(self, argv: tuple[str, ...]) -> tuple[int, str]: ...


class AdbRunner:
    """Runner ADB nyata (belum diuji ke perangkat pada tahap persiapan).

    Tanpa shell, timeout keras, stderr tidak diteruskan mentah ke
    detail (bisa memuat path/serial; cukup exit code).
    """

    def __init__(self, adb_path: str, serial: str, *, timeout_s: float = 3.0):
        if not adb_path.startswith("/"):
            raise AndroidConfigError("adb_path wajib path absolut")
        if not _SERIAL_RE.match(serial or ""):
            raise AndroidConfigError(f"serial tidak valid: {serial!r}")
        if not (0 < timeout_s <= 30):
            raise AndroidConfigError("timeout_s wajib (0, 30]")
        self.adb_path, self.serial, self.timeout_s = adb_path, serial, timeout_s

    def run(self, argv: tuple[str, ...]) -> tuple[int, str]:
        if not argv or any(not _TOKEN_RE.match(t) for t in argv):
            return 126, "token perintah di luar pola aman; tidak dijalankan"
        full = (self.adb_path, "-s", self.serial, "shell", "input", *argv)
        try:
            p = subprocess.run(full, capture_output=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            return 124, "adb timeout; efek aksi tidak diketahui"
        except OSError as e:
            return 127, f"adb tidak bisa dijalankan: {e.__class__.__name__}"
        return p.returncode, "" if p.returncode == 0 else f"adb exit {p.returncode}"


@dataclass
class AndroidAdapter:
    classifier: Classifier
    frames: LatestFrameBuffer
    runner: CommandRunner
    actions: Mapping[str, ActionSpec]
    screen_size: tuple[int, int]  # piksel layar utama (w, h)
    clock: object = field(default_factory=RealClock)
    stale_after_s: float = 0.5
    debounce_k: int = 2
    min_act_confidence: float = 0.85
    # Frame referensi layar penuh per state (opsional, hasil kalibrasi):
    # act menolak bila diff rata-rata seluruh frame melewati ambang,
    # menangkap overlay/popup di luar ROI template.
    reference_frames: Mapping[str, Frame] = field(default_factory=dict)
    max_full_diff: float = 25.0
    # Kill switch bersama bridge_policy: True/callable. Aksi global
    # (Back/Home) bebas syarat bukti layar, tetapi tidak bebas ini.
    kill_switch: object = False

    def __post_init__(self) -> None:
        w, h = self.screen_size
        if not (isinstance(w, int) and isinstance(h, int)
                and not isinstance(w, bool) and not isinstance(h, bool)
                and w > 0 and h > 0):
            raise AndroidConfigError("screen_size wajib (w, h) bilangan bulat > 0")
        if not self.actions:
            raise AndroidConfigError("allowlist aksi tidak boleh kosong")
        for name, spec in self.actions.items():
            if not _ACTION_NAME_RE.match(name):
                raise AndroidConfigError(f"nama aksi tidak valid: {name!r}")
            if not isinstance(spec, ActionSpec):
                raise AndroidConfigError(f"aksi {name!r} bukan ActionSpec")
        if not (0 < self.stale_after_s <= 10):
            raise AndroidConfigError("stale_after_s wajib (0, 10]")
        if not (0 < self.min_act_confidence <= 1):
            raise AndroidConfigError("min_act_confidence wajib (0, 1]")
        self.actions = MappingProxyType(dict(self.actions))
        self.reference_frames = MappingProxyType(dict(self.reference_frames))
        self._debouncer = Debouncer(self.debounce_k)
        self._obs_seq = 0
        self._last_fed_key: tuple[int, int] | None = None
        self._last_debounced = None
        self._last_captured_at: float | None = None
        self._last_sent_at: float | None = None
        self._closed = False

    def capabilities(self) -> frozenset[str]:
        return frozenset(self.actions)

    def _classify_latest(self, now: float):
        """(sample, classification|None, error|None) untuk frame terbaru."""
        sample = self.frames.latest()
        if sample is None:
            return None, None, "no_frame"
        if not (0.0 <= now - sample.captured_at <= self.stale_after_s):
            return sample, None, "stale_frame"
        return sample, self.classifier.classify(sample.frame), None

    def observe(self) -> Observation:
        now = self.clock.now()
        self._obs_seq += 1
        if self._closed:
            ts = self._last_captured_at if self._last_captured_at is not None else now
            return Observation(UNKNOWN, ts, self._obs_seq, 0.0,
                               {"error": "closed"}, "adapter sudah ditutup")
        sample, cls, err = self._classify_latest(now)
        if err == "no_frame":
            self._debouncer.reset()
            self._last_debounced = None
            ts = self._last_captured_at if self._last_captured_at is not None else now
            return Observation(UNKNOWN, ts, self._obs_seq, 0.0,
                               {"error": "no_frame"}, "belum ada frame")
        facts = {
            "frame_seq": sample.seq,
            "frame_age_ms": round(max(0.0, now - sample.captured_at) * 1000),
            "frame_size": [sample.frame.width, sample.frame.height],
            "dropped_frames": self.frames.dropped,
        }
        if err == "stale_frame":
            self._debouncer.reset()
            facts["error"] = "stale_frame"
            return Observation(UNKNOWN, sample.captured_at, self._obs_seq, 0.0,
                               facts, "frame basi; stream mungkin berhenti")
        facts["scores"] = {k: round(v, 3) for k, v in cls.scores.items()}
        facts["raw_state"] = cls.state
        self._last_captured_at = max(sample.captured_at,
                                     self._last_captured_at or sample.captured_at)
        if self._last_sent_at is not None and sample.captured_at <= self._last_sent_at:
            # Frame yang tampil sebelum aksi terakhir: bukan bukti transisi
            # dan tidak boleh mengisi streak debounce state sesudah aksi.
            facts["error"] = "pre_action_frame"
            return Observation(UNKNOWN, sample.captured_at, self._obs_seq, 0.0,
                               facts, "menunggu frame sesudah aksi terakhir")
        key = (id(self.frames), sample.seq)
        if key != self._last_fed_key:
            if self._last_fed_key is not None and key[0] != self._last_fed_key[0]:
                self._debouncer.reset()  # buffer diganti: streak lama gugur
            self._last_fed_key = key
            deb = self._debouncer.feed(cls.state, cls.confidence)
            self._last_debounced = deb
        else:
            deb = self._last_debounced
        if deb is None:
            facts["debounce_streak"] = 0
            return Observation(UNKNOWN, sample.captured_at, self._obs_seq, 0.0,
                               facts, cls.reason)
        facts["debounce_streak"] = deb.streak
        return Observation(deb.state, sample.captured_at, self._obs_seq,
                           deb.confidence, facts, cls.reason)

    def act(self, action: Action) -> ActResult:
        if self._closed:
            return ActResult(False, self.clock.now(), "adapter sudah ditutup; tidak dikirim")
        if not action.rule_state:
            return ActResult(False, self.clock.now(),
                             "ditolak tanpa efek: rule_state kosong")
        spec = self.actions.get(action.name)
        if spec is None:
            return ActResult(False, self.clock.now(),
                             f"aksi {action.name!r} di luar allowlist; tidak dikirim")
        try:
            kill = self.kill_switch() if callable(self.kill_switch) \
                else bool(self.kill_switch)
        except Exception:
            kill = True  # kill switch tidak terbaca = anggap aktif
        if kill:
            return ActResult(False, self.clock.now(),
                             "ditolak tanpa efek: kill switch aktif")
        now = self.clock.now()
        sample, cls, err = self._classify_latest(now)
        if err is not None:
            return ActResult(False, now,
                             f"ditolak tanpa efek: {err} saat cek ulang sebelum aksi")
        if cls.state != action.rule_state:
            return ActResult(False, now,
                             f"ditolak tanpa efek: state sekarang {cls.state!r} "
                             f"bukan rule_state {action.rule_state!r}")
        if self._last_debounced is None or self._last_debounced.state != action.rule_state:
            return ActResult(False, now,
                             "ditolak tanpa efek: state ter-debounce belum "
                             f"{action.rule_state!r}")
        frame_aspect = sample.frame.width / sample.frame.height
        screen_aspect = self.screen_size[0] / self.screen_size[1]
        # Back/Home global: frame segar + state cocok + debounce +
        # confidence tetap wajib; yang dilonggarkan hanya aspect/ref diff.
        if spec.kind != "key" \
                and abs(frame_aspect - screen_aspect) / screen_aspect > 0.05:
            return ActResult(False, now,
                             "ditolak tanpa efek: orientasi/rasio frame tidak "
                             "cocok screen_size (rotasi?)")
        ref = self.reference_frames.get(action.rule_state) \
            if spec.kind != "key" else None
        if ref is not None:
            if (ref.width, ref.height) != (sample.frame.width, sample.frame.height):
                return ActResult(False, now,
                                 "ditolak tanpa efek: ukuran frame referensi beda")
            if diff_mean_abs(ref, sample.frame) > self.max_full_diff:
                return ActResult(False, now,
                                 "ditolak tanpa efek: layar penuh beda dari "
                                 "referensi (overlay/popup di luar ROI?)")
        if cls.confidence < self.min_act_confidence:
            return ActResult(False, now,
                             f"ditolak tanpa efek: confidence {cls.confidence:.2f} "
                             f"< {self.min_act_confidence}")
        gate = check_action(
            spec.kind,
            evidence_strong=cls.confidence >= self.min_act_confidence,
            screen_matches=cls.state == action.rule_state,
            kill_switch=False)
        if not gate.allowed:
            return ActResult(False, now,
                             f"ditolak tanpa efek: {gate.detail}")
        argv = spec.argv_tail(*self.screen_size)
        code, detail = self.runner.run(argv)
        sent_at = self.clock.now()
        # Apa pun hasilnya, streak lama tidak boleh membuktikan state
        # sesudah aksi; frame pra-aksi juga tidak di-feed (lihat observe).
        self._last_sent_at = sent_at
        self._debouncer.reset()
        self._last_debounced = None
        if code != 0:
            return ActResult(False, sent_at,
                             detail or f"runner exit {code}; efek tidak diketahui")
        return ActResult(True, sent_at, f"{action.name} terkirim")

    def close(self) -> None:
        self._closed = True
