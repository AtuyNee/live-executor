"""Alur masuk/settle Android: resume state, jangan pernah force-stop rutin.

Insiden fase B/C/D 20 Des 2026 13:32-13:49 WIB: refleks START cepat
(71-87 ms), tetapi skrip menjalankan `am force-stop` + launch di SETIAP
run. Settle sesudah START gagal mengenali layar connecting, unknown
stabil menghentikan run, lalu run berikutnya menutup game yang sedang
loading dan membuka lagi. pengguna melihat game ditutup berulang.

Modul ini memisahkan KEPUTUSAN alur dari eksekusi ADB supaya bisa dites
offline. Aturan yang ditegakkan:

1. Tidak ada force-stop di alur rutin. Modul ini bahkan tidak mengenal
   aksi itu; satu-satunya aksi pembuka adalah "launch" dan itu pun
   hanya bila game terbukti belum berjalan.
2. Resume dari state saat itu: game yang sudah berjalan (loading,
   START ready, connecting, popup, menu) dilanjutkan apa adanya.
3. State tunggu sah (connecting/loading hitam) ditunggu sabar dengan
   timeout panjang terukur + event berkala, tanpa input, tanpa restart.
4. Unknown stabil = eskalasi dan berhenti. Bukan run ulang, bukan
   force-stop, bukan tap tebakan.
5. Satu sesi stream persisten melintasi START -> connecting -> main ->
   menu; keputusan di sini tidak pernah meminta stream/launch ulang.

Alur perantara secara sederhana (lihat ALUR.md):
mata frame segar -> kenali state -> persegi aman -> aksi lokal ->
verifikasi transisi -> unknown/gated eskalasi ke Muse supervisor.
Muse bukan pengetuk manual; ia menentukan tujuan/batas dan menangani
pengecualian.
"""
from __future__ import annotations

from dataclasses import dataclass

# Inti global: state konkret berasal dari profil aplikasi, bukan kernel.
# Profil memasok wait/resume states; default kosong berarti unknown
# ditangani konservatif (tunggu singkat lalu eskalasi).
WAIT_STATES = frozenset()
RESUME_STATES = frozenset()
CONNECTING_TIMEOUT_S = 600.0
WAIT_EVENT_EVERY_S = 15.0
UNKNOWN_STABLE_S = 20.0


@dataclass(frozen=True)
class FlowProfile:
    """Konfigurasi state per aplikasi untuk alur global yang sama."""
    wait_states: frozenset = WAIT_STATES
    resume_states: frozenset = RESUME_STATES
    wait_timeout_s: float = CONNECTING_TIMEOUT_S
    unknown_stable_s: float = UNKNOWN_STABLE_S
    event_every_s: float = WAIT_EVENT_EVERY_S


@dataclass(frozen=True)
class EntryDecision:
    action: str  # resume | launch | wait | escalate
    reason: str


def decide_entry(*, observed_state: str | None, game_running: bool,
                 foreground_is_game: bool | None,
                 profile: FlowProfile | None = None) -> EntryDecision:
    """Keputusan awal sesi dari state teramati + bukti proses.

    - State game dikenal -> resume, apa pun status prosesnya (frame
      segar adalah bukti terkuat).
    - Game berjalan tapi state belum dikenal (mis. portrait/splash/
      connecting belum terklasifikasi) -> wait: tunggu state jelas,
      JANGAN launch ulang apalagi force-stop.
    - Game tidak berjalan -> launch satu kali.
    - Bukti bertentangan (foreground game tapi proses tidak ada) ->
      escalate; jangan menebak dengan menutup/membuka apa pun.
    """
    resume_states = profile.resume_states if profile else RESUME_STATES
    if observed_state in resume_states:
        return EntryDecision("resume", f"state dikenal: {observed_state}")
    if game_running:
        return EntryDecision(
            "wait",
            "game sudah berjalan; tunggu state jelas, jangan launch ulang")
    if foreground_is_game:
        return EntryDecision(
            "escalate",
            "foreground game tetapi proses tidak ditemukan; bukti bertentangan")
    return EntryDecision("launch", "game belum berjalan; launch satu kali")


@dataclass
class WaitPolicy:
    """Kebijakan tunggu satu fase settle, murni dan bisa dites.

    feed(state, now) -> "wait" | "done" | "escalate".
    - state target -> done.
    - state tunggu sah -> wait sampai timeout panjang; event berkala
      ditandai lewat `event_due`.
    - unknown -> wait hanya selama UNKNOWN_STABLE_S, lalu escalate.
    Tidak ada jalur yang menghasilkan input/restart/force-stop.
    """

    targets: frozenset
    wait_states: frozenset = WAIT_STATES
    wait_timeout_s: float = CONNECTING_TIMEOUT_S
    unknown_stable_s: float = UNKNOWN_STABLE_S
    event_every_s: float = WAIT_EVENT_EVERY_S

    def __post_init__(self):
        self._wait_since: float | None = None
        self._unknown_since: float | None = None
        self._last_event_at: float | None = None
        self.event_due = False
        self.waited_s = 0.0

    @classmethod
    def from_profile(cls, targets: frozenset, profile: FlowProfile):
        return cls(targets=targets, wait_states=profile.wait_states,
                   wait_timeout_s=profile.wait_timeout_s,
                   unknown_stable_s=profile.unknown_stable_s,
                   event_every_s=profile.event_every_s)

    def feed(self, state: str | None, now: float) -> str:
        self.event_due = False
        if state in self.targets:
            self._wait_since = self._unknown_since = None
            return "done"
        if state in self.wait_states:
            self._unknown_since = None
            if self._wait_since is None:
                self._wait_since = now
                self._last_event_at = now
                self.event_due = True
            self.waited_s = now - self._wait_since
            if self.waited_s > self.wait_timeout_s:
                return "escalate"
            if self._last_event_at is not None \
                    and now - self._last_event_at >= self.event_every_s:
                self._last_event_at = now
                self.event_due = True
            return "wait"
        # unknown / portrait / state lain yang tidak diharapkan di sini
        if self._unknown_since is None:
            self._unknown_since = now
        if now - self._unknown_since >= self.unknown_stable_s:
            return "escalate"
        return "wait"
