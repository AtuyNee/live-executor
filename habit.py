"""Kebiasaan (behavior/habit) untuk elemen skeleton.

Gagasan: yang sering dilakukan jadi lebih cepat dan tidak melewati
pertimbangan yang merepotkan; yang ditinggalkan tidak ikut dipertimbangkan.

Batas yang ditegakkan modul ini (20 Des 2026):
- Habit hanya menghapus pertimbangan Muse + jeda tetap. Ia TIDAK
  menghapus mata: fingerprint layar, presence elemen, dan verifikasi
  state tujuan tetap jalan di fast-path (biayanya milidetik).
- Habit tidak pernah menaikkan kepercayaan elemen gated/forbidden.
  risk berasal dari skeleton hasil review, bukan dari riwayat sukses.
- Decay hanya mengubah urutan kandidat yang disodorkan ke Muse.
  Aturan keamanan dan pengenalan popup langka tidak pernah luruh.
- Kunci habit menyertakan fingerprint_version: game update / template
  berubah = habit layar itu reset.

Fungsi murni dengan jam suntikan (now = detik monotonik/epoch dari
pemanggil) agar bisa dites deterministik.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

HALF_LIFE_S = 7 * 86400.0
DECAY_CANDIDATE_S = 14 * 86400.0
PROMOTE_MIN_STREAK = 5
PROMOTE_MIN_SCORE = 0.90
FAIL_COOLDOWN_S = 86400.0


@dataclass
class HabitRecord:
    screen: str
    element_id: str
    fingerprint_version: str
    attempts: list = field(default_factory=list)  # (t, ok, latency_ms, unknown_fail)
    last_used: float = 0.0

    def _effective(self, now: float) -> tuple[float, float]:
        ok_eff = fail_eff = 0.0
        for t, ok, _lat, _unk in self.attempts:
            w = 0.5 ** (max(0.0, now - t) / HALF_LIFE_S)
            if ok:
                ok_eff += w
            else:
                fail_eff += w
        return ok_eff, fail_eff

    def score(self, now: float) -> float:
        """Wilson lower bound (z=1.64) atas sukses/gagal berbobot luruh."""
        ok_eff, fail_eff = self._effective(now)
        n = ok_eff + fail_eff
        if n <= 0:
            return 0.0
        p, z = ok_eff / n, 1.64
        denom = 1 + z * z / n
        centre = p + z * z / (2 * n)
        margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
        return max(0.0, (centre - margin) / denom)

    @property
    def streak_ok(self) -> int:
        n = 0
        for _t, ok, _lat, _unk in reversed(self.attempts):
            if not ok:
                break
            n += 1
        return n

    @property
    def recent_unknown_fail(self) -> bool:
        return any((not ok) and unk for _t, ok, _lat, unk in self.attempts[-10:])

    @property
    def fails_in_last_10(self) -> int:
        return sum(1 for _t, ok, _l, _u in self.attempts[-10:] if not ok)

    def last_fail_at(self) -> float | None:
        for t, ok, _l, _u in reversed(self.attempts):
            if not ok:
                return t
        return None

    def p95_latency_ms(self) -> float | None:
        lats = sorted(lat for _t, ok, lat, _u in self.attempts[-20:]
                      if ok and lat is not None)
        if not lats:
            return None
        return lats[min(len(lats) - 1, math.ceil(0.95 * len(lats)) - 1)]


class HabitBook:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str, str], HabitRecord] = {}

    def _key(self, screen, element_id, fingerprint_version):
        return (screen, element_id, fingerprint_version)

    def record(self, screen: str, element_id: str, fingerprint_version: str,
               *, ok: bool, latency_ms: float | None, now: float,
               unknown_fail: bool = False) -> HabitRecord:
        key = self._key(screen, element_id, fingerprint_version)
        rec = self.records.setdefault(
            key, HabitRecord(screen, element_id, fingerprint_version))
        rec.attempts.append((now, ok, latency_ms, unknown_fail))
        rec.attempts = rec.attempts[-100:]
        rec.last_used = now
        return rec

    def get(self, screen, element_id, fingerprint_version) -> HabitRecord | None:
        return self.records.get(self._key(screen, element_id, fingerprint_version))

    def fast_path(self, screen: str, element_id: str,
                  fingerprint_version: str, *, risk: str, now: float,
                  margin_ok: bool = True) -> bool:
        """Boleh jalan tanpa bertanya Muse dan tanpa jeda tetap?

        Syarat semua wajib. risk gated/forbidden TIDAK PERNAH fast-path,
        berapa pun riwayat suksesnya.
        """
        if risk not in ("safe", "reversible"):
            return False
        if not margin_ok:
            return False
        rec = self.get(screen, element_id, fingerprint_version)
        if rec is None:
            return False
        if rec.streak_ok < PROMOTE_MIN_STREAK:
            return False
        if rec.score(now) < PROMOTE_MIN_SCORE:
            return False
        last_fail = rec.last_fail_at()
        if last_fail is not None and now - last_fail < FAIL_COOLDOWN_S:
            return False
        if rec.fails_in_last_10 >= 2 or rec.recent_unknown_fail:
            return False
        return True

    def timeout_ms(self, screen, element_id, fingerprint_version, *,
                   risk: str, now: float, default_ms: int) -> int:
        """Fast-path memakai p95 terpelajari x1.5 (dijepit), selain itu
        timeout penuh dari skeleton. Verifikasi tidak dihapus, hanya
        tenggatnya yang disesuaikan bukti."""
        if self.fast_path(screen, element_id, fingerprint_version,
                          risk=risk, now=now):
            rec = self.get(screen, element_id, fingerprint_version)
            p95 = rec.p95_latency_ms() if rec else None
            if p95:
                return int(max(800, min(default_ms, p95 * 1.5)))
        return default_ms

    def candidates(self, now: float) -> list[HabitRecord]:
        """Kandidat yang disodorkan ke Muse, terurut skor. Habit yang
        tidak dipakai >14 hari keluar dari daftar (decay pertimbangan),
        tetapi catatannya tetap disimpan dan aturan risiko tidak berubah."""
        live = [r for r in self.records.values()
                if now - r.last_used <= DECAY_CANDIDATE_S]
        return sorted(live, key=lambda r: r.score(now), reverse=True)
