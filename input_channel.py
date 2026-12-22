"""Kanal input persisten Android: shell ADB jangka panjang + fallback aman.

Masalah lama: tiap tap spawn proses `adb shell input tap` baru
(overhead proses lokal + handshake ADB per aksi; roundtrip terukur di
perangkat pengguna 0,285-0,447 dtk lewat Tailscale, sebagian overhead spawn).

Modul ini memegang SATU proses `adb -s SERIAL shell` persisten dan
mengirim perintah `input ...` lewat stdin-nya, menunggu penanda
selesai unik per perintah di stdout. Tanpa HP pun logikanya teruji
penuh lewat proses palsu (test_input_channel.py).

Keamanan:
- Token perintah wajib cocok ^[A-Z0-9_]+$ (angka/keycode allowlist),
  sama seperti android_adapter.AdbRunner. Tidak ada string bebas yang
  pernah masuk shell HP.
- Fallback ke runner sekali-jalan (subprocess) HANYA bila kanal mati
  SEBELUM perintah terkirim (spawn gagal / pipa sudah tertutup).
  Bila perintah sudah terkirim tetapi penanda selesai tidak tiba
  (timeout), efek aksi TIDAK DIKETAHUI: tidak ada retry/fallback
  untuk aksi yang sama, karena tap ganda bisa berbahaya. Hasil
  ditandai effect_known=False dan pemanggil wajib mengeskalasi /
  memverifikasi dari frame, bukan mengulang.
- Circuit breaker: kegagalan beruntun membuka sirkuit; selama terbuka
  perintah ditolak cepat (atau fallback sekali-jalan bila diizinkan
  dan perintah belum terkirim). Setelah cooldown, satu percobaan
  half-open; sukses menutup, gagal membuka lagi dengan backoff.
  Ini mencegah banjir proses/tunnel seperti insiden restart loop.
- Satu perintah dalam satu waktu (lock): penanda selesai tidak bisa
  tertukar antar-aksi.

Batas jujur: belum dibuktikan ke perangkat nyata. `adb shell` interaktif
lewat forwarder Tailscale bisa berperilaku beda (buffering stdout,
PTY, prompt). Penanda memakai `echo` sehingga buffering baris
seharusnya cukup, tetapi itu yang tinggal dibuktikan saat perangkat siap.
Kanal kontrol scrcpy (pesan biner) belum diimplementasikan: formatnya
belum terverifikasi dari sumber resmi di sini, dan menebak format
biner untuk input adalah persis pola yang dilarang.
"""
from __future__ import annotations

import re
import select
import subprocess
import threading
import time
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"^[A-Z0-9_]+$")
_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,64}$")
_MARKER = "__LE_DONE_"


class InputChannelError(ValueError):
    pass


@dataclass
class InputResult:
    ok: bool
    exit_code: int | None
    sent_at: float          # monotonik, setelah perintah terkirim/ack
    channel: str            # persistent | fallback | rejected
    effect_known: bool      # False = perintah mungkin sudah jalan
    detail: str = ""


class CircuitBreaker:
    """Buka setelah N gagal beruntun; half-open satu percobaan."""

    def __init__(self, *, failure_threshold: int = 3,
                 cooldown_s: float = 5.0, max_cooldown_s: float = 60.0,
                 clock=time.monotonic):
        self.threshold = failure_threshold
        self.cooldown_s = cooldown_s
        self.max_cooldown_s = max_cooldown_s
        self._clock = clock
        self.failures = 0
        self.open_until: float | None = None
        self._cooldown = cooldown_s

    def allow(self) -> bool:
        if self.open_until is None:
            return True
        return self._clock() >= self.open_until  # half-open

    def record_success(self) -> None:
        self.failures = 0
        self.open_until = None
        self._cooldown = self.cooldown_s

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold or self.open_until is not None:
            self.open_until = self._clock() + self._cooldown
            self._cooldown = min(self.max_cooldown_s, self._cooldown * 2)

    @property
    def is_open(self) -> bool:
        return self.open_until is not None and not self.allow()


class PersistentAdbShell:
    """Satu proses `adb shell` persisten untuk perintah `input ...`.

    popen_factory disuntikkan untuk test: callable(argv) -> proses
    dengan stdin/stdout biner, poll(), terminate().
    fallback: callable(argv_tuple) -> (exit_code, detail), mis.
    android_adapter.AdbRunner.run. Hanya dipakai sebelum terkirim.
    """

    def __init__(self, adb_path: str, serial: str, *,
                 timeout_s: float = 3.0,
                 popen_factory=None,
                 fallback=None,
                 breaker: CircuitBreaker | None = None,
                 clock=time.monotonic):
        if not adb_path.startswith("/"):
            raise InputChannelError("adb_path wajib path absolut")
        if not _SERIAL_RE.match(serial or ""):
            raise InputChannelError("serial tidak valid")
        if not (0 < timeout_s <= 30):
            raise InputChannelError("timeout_s wajib (0, 30]")
        self.adb_path, self.serial = adb_path, serial
        self.timeout_s = timeout_s
        self._popen = popen_factory or self._default_popen
        self._fallback = fallback
        self.breaker = breaker or CircuitBreaker(clock=clock)
        self._clock = clock
        self._proc = None
        self._seq = 0
        self._lock = threading.Lock()
        self.stats = {"persistent": 0, "fallback": 0, "rejected": 0,
                      "unknown_effect": 0, "spawn": 0}

    def _default_popen(self, argv):
        return subprocess.Popen(argv, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)

    # -- siklus hidup -------------------------------------------------
    def _ensure_proc(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._proc = None
        try:
            self._proc = self._popen(
                (self.adb_path, "-s", self.serial, "shell"))
        except OSError:
            return False
        self.stats["spawn"] += 1
        return self._proc.poll() is None

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass

    # -- kirim ---------------------------------------------------------
    def run_input(self, argv: tuple[str, ...]) -> InputResult:
        """argv = token sesudah `input`, mis. ("tap", "360", "800").

        Token pertama huruf kecil (tap/swipe/keyevent) diizinkan dari
        allowlist tetap; sisanya wajib ^[A-Z0-9_]+$.
        """
        if not argv or argv[0] not in ("tap", "swipe", "keyevent") \
                or any(not _TOKEN_RE.match(t) for t in argv[1:]):
            self.stats["rejected"] += 1
            return InputResult(False, 126, self._clock(), "rejected",
                               True, "token di luar allowlist")
        with self._lock:
            return self._run_locked(argv)

    def _fallback_or_reject(self, argv, detail: str) -> InputResult:
        if self._fallback is not None:
            rc, det = self._fallback(argv)
            self.stats["fallback"] += 1
            return InputResult(rc == 0, rc, self._clock(), "fallback",
                               rc != 124, det or detail)
        self.stats["rejected"] += 1
        return InputResult(False, None, self._clock(), "rejected",
                           True, detail)

    def _run_locked(self, argv) -> InputResult:
        if not self.breaker.allow():
            # Sirkuit terbuka: perintah BELUM terkirim, fallback aman.
            return self._fallback_or_reject(
                argv, "circuit breaker terbuka; kanal persisten dilewati")
        if not self._ensure_proc():
            self.breaker.record_failure()
            return self._fallback_or_reject(
                argv, "spawn adb shell gagal sebelum perintah terkirim")
        self._seq += 1
        marker = f"{_MARKER}{self._seq}__"
        cmd = ("input " + " ".join(argv)
               + f"; echo {marker}:$?\n").encode()
        try:
            self._proc.stdin.write(cmd)
            self._proc.stdin.flush()
        except (OSError, ValueError):
            # Pipa putus saat menulis: perintah mungkin sebagian
            # terkirim -> efek tidak diketahui, JANGAN fallback.
            self.breaker.record_failure()
            self.close()
            self.stats["unknown_effect"] += 1
            return InputResult(False, None, self._clock(), "persistent",
                               False, "pipa putus saat menulis; efek "
                                      "tidak diketahui, tidak diulang")
        sent_at = self._clock()
        rc = self._wait_marker(marker)
        if rc is None:
            # Terkirim tetapi ack tidak tiba: efek tidak diketahui.
            self.breaker.record_failure()
            self.close()
            self.stats["unknown_effect"] += 1
            return InputResult(False, None, sent_at, "persistent",
                               False, "ack timeout; efek tidak diketahui, "
                                      "tidak diulang")
        self.breaker.record_success()
        self.stats["persistent"] += 1
        return InputResult(rc == 0, rc, sent_at, "persistent", True)

    def _wait_marker(self, marker: str) -> int | None:
        """Baca stdout sampai 'MARKER:<rc>'. None = timeout/EOF."""
        deadline = self._clock() + self.timeout_s
        buf = b""
        fd = self._proc.stdout.fileno()
        needle = (marker + ":").encode()
        while True:
            idx = buf.find(needle)
            if idx >= 0:
                tail = buf[idx + len(needle):idx + len(needle) + 8]
                m = re.match(rb"(-?\d+)", tail)
                if m:
                    return int(m.group(1))
                # Angka belum lengkap; lanjut baca.
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            r, _, _ = select.select([fd], [], [], remaining)
            if not r:
                return None
            chunk = self._proc.stdout.read1(4096) \
                if hasattr(self._proc.stdout, "read1") \
                else self._proc.stdout.read(4096)
            if not chunk:
                return None  # EOF: shell mati sesudah perintah terkirim
            buf += chunk
            if len(buf) > 65536:  # keluaran tak terduga; jangan tumbuh
                buf = buf[-4096:]
