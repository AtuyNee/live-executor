"""Navigator refleks lokal + pengaman pipa frame & RAM.

Hasil diskusi Muse–Claude atas penilaian pengguna (20 Des 2026):
kegagalan sesi pemetaan bukan "ragu", tetapi buta lalu menebak —
setiap observasi no_frame, tetapi script tetap tap START terjadwal dan
back buta. Modul ini menegakkan kebalikannya:

- Buta = berhenti input. Tidak ada frame segar > blind_after_s berarti
  eskalasi, TIDAK ada tap/back tebakan.
- Loop lokal berjalan tanpa Muse untuk state dikenal berisiko
  safe/reversible. Muse dipanggil hanya saat unknown stabil, elemen
  gated, kegagalan berulang, buta, atau tujuan selesai.
- Verifikasi proporsional risiko: fast-path menghapus pertimbangan
  Muse + jeda tetap, bukan fingerprint/presence/verifikasi tujuan.
- Kausalitas: frame yang tiba sebelum sent_at + L_pipa tidak boleh
  memverifikasi aksi (frame bisa ditangkap sebelum tap).
- Satu pemilik pipa per serial (flock) + token bucket proses ADB/tunnel
  baru, agar anti-pola banjir tunnel tidak terulang.
- Guard RAM HP realistis game native: MemAvailable 1,1-1,5 GB itu
  wajar (kata pengguna, dan memang cara Android bekerja). Berhenti hanya
  pada bukti nyata: game mati/PID berganti, foreground berganti tanpa
  tap, atau MemAvailable sangat rendah DAN swap hampir habis menetap.

Modul ini tidak menyentuh perangkat: sumber frame dan pengirim tap
disuntikkan pemanggil, sehingga seluruhnya bisa dites offline/replay.
"""
from __future__ import annotations

import fcntl
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from habit import HabitBook
from perception import Frame
from playbook import UNKNOWN
from skeleton import Element, Skeleton


# --------------------------------------------------------------------------
# Pengaman pipa: satu pemilik + token bucket

class PipeOwnershipError(RuntimeError):
    pass


class PipeLock:
    """flock per serial: hanya satu pemilik pipa frame per perangkat."""

    def __init__(self, serial: str, lock_dir: str | Path = "/tmp"):
        safe = "".join(c if c.isalnum() or c in "._-" else "_"
                       for c in serial)
        self.path = Path(lock_dir) / f"live-executor-pipe-{safe}.lock"
        self._fd: int | None = None

    def acquire(self) -> "PipeLock":
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise PipeOwnershipError(
                f"pipa {self.path.name} sudah dimiliki proses lain") from None
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


class TokenBucket:
    """Batas proses ADB/tunnel baru per menit, global semua komponen."""

    def __init__(self, capacity: int = 6, refill_per_s: float = 6 / 60):
        self.capacity, self.refill = capacity, refill_per_s
        self.tokens = float(capacity)
        self.updated: float | None = None

    def allow(self, now: float) -> bool:
        if self.updated is not None:
            self.tokens = min(self.capacity,
                              self.tokens + (now - self.updated) * self.refill)
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


@dataclass
class LinkSignals:
    """Tiga sinyal yang dulu tercampur: link hidup != konten berubah."""
    last_packet_at: float | None = None
    content_changed_at: float | None = None
    last_frame_at: float | None = None

    def packet(self, now: float, *, content_changed: bool) -> None:
        self.last_packet_at = now
        self.last_frame_at = now
        if content_changed:
            self.content_changed_at = now

    def link_alive(self, now: float, within_s: float = 1.0) -> bool:
        return (self.last_packet_at is not None
                and now - self.last_packet_at <= within_s)

    def frame_age_s(self, now: float) -> float | None:
        return None if self.last_frame_at is None else now - self.last_frame_at

    def blind(self, now: float, blind_after_s: float = 2.0) -> bool:
        """Buta = tidak ada paket/frame sama sekali. Layar statis dengan
        link hidup BUKAN buta."""
        return not self.link_alive(now, blind_after_s)


# --------------------------------------------------------------------------
# Guard RAM HP (realistis game native)

@dataclass
class RamGuard:
    low_available_mb: int = 300
    low_swap_free_mb: int = 200
    sustain_s: float = 30.0
    _low_since: float | None = field(default=None, init=False)

    def check(self, *, mem_available_mb: int, swap_free_mb: int,
              game_alive: bool, foreground_expected: bool,
              now: float) -> str | None:
        """None = lanjut. String = alasan berhenti sungguhan.

        MemAvailable 1,1-1,5 GB saat game native tidak memicu apa pun.
        """
        if not game_alive:
            return "proses game mati/berganti (kemungkinan dibunuh LMK)"
        if not foreground_expected:
            return "foreground berganti tanpa tap kami"
        low = (mem_available_mb < self.low_available_mb
               and swap_free_mb < self.low_swap_free_mb)
        if not low:
            self._low_since = None
            return None
        if self._low_since is None:
            self._low_since = now
            return None
        if now - self._low_since >= self.sustain_s:
            return (f"MemAvailable {mem_available_mb} MB dan SwapFree "
                    f"{swap_free_mb} MB menetap >{self.sustain_s:.0f} dtk")
        return None


# --------------------------------------------------------------------------
# Navigator

@dataclass
class Observation:
    state: str
    confidence: float
    frame: Frame | None
    captured_at: float  # jam monotonik saat frame selesai diterima
    margin_ok: bool = True
    # Kandidat terstruktur (mis. probe UIAutomator) untuk layar unknown:
    # elemen safe hasil klasifikasi label; gated/forbidden tidak dipakai.
    structured_candidates: tuple = ()


def verification_mode(el: Element) -> str:
    """Tier verifikasi proporsional risiko (prinsip pengguna 22 Des 2026).

    Navigasi normal memang dibuat developer untuk diklik: jalan cepat
    tanpa menunggu verifikasi transisi. Reversible: verifikasi ringan.
    Gated/forbidden/popup iklan: eskalasi, tidak pernah otomatis.
    """
    if el.risk in ("gated", "forbidden"):
        return "escalate"
    if el.info.get("ad") or el.info.get("popup_ad"):
        return "escalate"
    if el.risk == "safe" and el.function in (
            "navigate", "dismiss", "view_only"):
        return "fast"
    return "light"


@dataclass
class NavEvent:
    kind: str  # acted | goal | escalate | wait | reflex
    detail: dict = field(default_factory=dict)


class Navigator:
    """Loop refleks satu langkah per panggilan step().

    observe() -> Observation, tap(x, y) -> sent_at (monotonik).
    Pemanggil menggerakkan step() tiap frame baru; tidak ada sleep tetap
    di sini dan tidak ada panggilan Muse di jalur safe/reversible.
    """

    def __init__(self, skeleton: Skeleton, habits: HabitBook, *,
                 fingerprint_version: str = "v1",
                 blind_after_s: float = 2.0,
                 pipeline_latency_s: float = 0.25,
                 unknown_escalate_s: float = 3.0,
                 min_confidence: float = 0.6,
                 wait_states: frozenset = frozenset(),
                 wait_timeout_s: float = 600.0):
        self.skeleton, self.habits = skeleton, habits
        self.fingerprint_version = fingerprint_version
        self.blind_after_s = blind_after_s
        self.pipeline_latency_s = pipeline_latency_s
        self.unknown_escalate_s = unknown_escalate_s
        self.min_confidence = min_confidence
        # State tunggu sah (mis. ak_connecting): ditunggu sabar tanpa
        # input sampai timeout panjang; bukan unknown, bukan alasan
        # restart/force-stop. Lihat android_flow.WaitPolicy.
        self.wait_states = wait_states
        self.wait_timeout_s = wait_timeout_s
        self.route: list[tuple[str, str]] = []
        self.reflexes: dict[str, str] = {}  # screen -> element_id
        self._pending: dict | None = None   # aksi menunggu verifikasi
        self._unknown_since: float | None = None
        self._structured_tried: set[str] = set()
        self._wait_since: float | None = None
        self.failures = 0

    def set_route(self, route: list[tuple[str, str]]) -> None:
        self.route = list(route)

    def set_reflex(self, screen: str, element_id: str) -> None:
        self.reflexes[screen] = element_id

    # -- verifikasi -------------------------------------------------------
    def _verify_pending(self, obs: Observation, now: float) -> NavEvent | None:
        p = self._pending
        if p is None:
            return None
        # Kausalitas: frame sebelum sent_at+L_pipa bisa ditangkap sebelum
        # tap; tidak boleh memverifikasi apa pun.
        if obs.captured_at < p["sent_at"] + self.pipeline_latency_s:
            return NavEvent("wait", {"reason": "frame pra-aksi",
                                     "element": p["element_id"]})
        if obs.state in p["expect"] and obs.confidence >= self.min_confidence:
            latency_ms = (now - p["sent_at"]) * 1000
            self.habits.record(p["screen"], p["element_id"],
                               self.fingerprint_version, ok=True,
                               latency_ms=latency_ms, now=now)
            self._pending = None
            self.failures = 0
            return NavEvent("acted", {"screen": p["screen"],
                                      "element": p["element_id"],
                                      "to": obs.state,
                                      "latency_ms": round(latency_ms, 1)})
        if now - p["sent_at"] > p["timeout_ms"] / 1000:
            self.habits.record(p["screen"], p["element_id"],
                               self.fingerprint_version, ok=False,
                               latency_ms=None, now=now,
                               unknown_fail=(obs.state == UNKNOWN))
            self._pending = None
            self.failures += 1
            return NavEvent("escalate", {
                "reason": "transisi tidak terverifikasi",
                "screen": p["screen"], "element": p["element_id"],
                "observed": obs.state, "failures": self.failures})
        return NavEvent("wait", {"reason": "menunggu transisi",
                                 "element": p["element_id"]})

    # -- satu langkah -------------------------------------------------------
    def step(self, obs: Observation | None, tap, *, now: float) -> NavEvent:
        # Buta = berhenti input. Ini aturan yang hilang di sesi 10:50.
        if obs is None or obs.frame is None \
                or now - obs.captured_at > self.blind_after_s:
            return NavEvent("escalate", {"reason": "blind_no_frame",
                                         "action_taken": None})
        # Tier fast: verifikasi yang cocok tidak menghabiskan satu
        # langkah; langsung lanjut memilih aksi berikutnya di step ini.
        if self._pending and self._pending.get("mode") == "fast" \
                and obs.captured_at >= self._pending["sent_at"] \
                + self.pipeline_latency_s \
                and obs.state in self._pending["expect"] \
                and obs.confidence >= self.min_confidence:
            pend, self._pending = self._pending, None
            self.habits.record(pend["screen"], pend["element_id"],
                               self.fingerprint_version, ok=True,
                               latency_ms=(now - pend["sent_at"]) * 1000,
                               now=now)
            self.failures = 0
        else:
            ev = self._verify_pending(obs, now)
            if ev is not None:
                return ev
        if obs.state in self.wait_states \
                and obs.confidence >= self.min_confidence:
            self._unknown_since = None
            if self._wait_since is None:
                self._wait_since = now
            waited = now - self._wait_since
            if waited > self.wait_timeout_s:
                return NavEvent("escalate", {
                    "reason": "wait_state_timeout", "state": obs.state,
                    "waited_s": round(waited, 1), "action_taken": None})
            return NavEvent("wait", {"reason": "wait_state",
                                     "state": obs.state,
                                     "waited_s": round(waited, 1)})
        self._wait_since = None
        if obs.state == UNKNOWN or obs.confidence < self.min_confidence:
            # Layar unknown tetapi ada struktur aman (UIAutomator):
            # pilih satu langkah navigasi safe yang belum dicoba,
            # bukan membeku. Gated/iklan tidak pernah dipilih.
            for cand in obs.structured_candidates:
                if verification_mode(cand) != "fast":
                    continue
                if cand.id in self._structured_tried:
                    continue
                self._structured_tried.add(cand.id)
                x, y = cand.tap_xy
                sent_at = tap(x, y)
                return NavEvent("acted", {
                    "screen": UNKNOWN, "element": cand.id,
                    "tap": [x, y], "via": "structured_safe",
                    "verification": "fast", "awaiting_verify": False,
                    "sent_at": sent_at})
            if self._unknown_since is None:
                self._unknown_since = now
            if now - self._unknown_since >= self.unknown_escalate_s:
                return NavEvent("escalate", {"reason": "unknown_stabil",
                                             "action_taken": None})
            return NavEvent("wait", {"reason": "unknown_transien"})
        self._unknown_since = None

        # Pilih elemen: refleks layar ini, atau langkah rute berikutnya.
        element_id = self.reflexes.get(obs.state)
        via = "reflex"
        if element_id is None and self.route and self.route[0][0] == obs.state:
            element_id, via = self.route[0][1], "route"
        if element_id is None:
            if not self.route:
                return NavEvent("goal", {"state": obs.state})
            return NavEvent("wait", {"reason": "menunggu layar rute",
                                     "state": obs.state,
                                     "want": self.route[0][0]})
        el: Element | None = self.skeleton.element(obs.state, element_id)
        if el is None:  # deny-by-default
            return NavEvent("escalate", {"reason": "elemen_tidak_di_skeleton",
                                         "screen": obs.state,
                                         "element": element_id})
        mode = verification_mode(el)
        if mode == "escalate":
            return NavEvent("escalate", {"reason": f"elemen_{el.risk}",
                                         "screen": obs.state,
                                         "element": element_id,
                                         "function": el.function})
        # Mata tetap jalan di fast-path: presence/enabled pada frame ini.
        if el.presence is not None and not el.presence.matches(obs.frame):
            return NavEvent("wait", {"reason": "presence_belum_cocok",
                                     "element": element_id})
        if el.enabled_when is not None \
                and not el.enabled_when.matches(obs.frame):
            return NavEvent("wait", {"reason": "belum_enabled",
                                     "element": element_id})
        fast = self.habits.fast_path(
            obs.state, element_id, self.fingerprint_version,
            risk=el.risk, now=now, margin_ok=obs.margin_ok)
        timeout_ms = self.habits.timeout_ms(
            obs.state, element_id, self.fingerprint_version, risk=el.risk,
            now=now, default_ms=int(el.flow.get("timeout_ms", 5000)))
        x, y = el.tap_xy
        sent_at = tap(x, y)
        if via == "route":
            self.route.pop(0)
        self._pending = {"screen": obs.state, "element_id": element_id,
                         "expect": el.expect, "sent_at": sent_at,
                         "timeout_ms": timeout_ms, "mode": mode}
        return NavEvent("reflex" if via == "reflex" else "acted", {
            "screen": obs.state, "element": element_id, "tap": [x, y],
            "fast_path": fast, "verification": mode,
            "awaiting_verify": True})
