"""CliJsonAdapter: adapter API/CLI lokal nyata lewat subprocess.

Pola lingkungan: satu perintah status yang mencetak JSON, dan perintah aksi
tetap per nama aksi. Kontrak wire (sama dengan payload HttpJsonAdapter):

    status : exit 0, stdout {"state": str, "confidence"?: [0,1], "seq"?: int>=0,
                             "age_s"?: >=0 | "captured_at_offset"?: <=0,
                             "facts"?: object, "detail"?: str}
    aksi   : exit 0 + stdout {"ok": true, ...}  -> aksi SUDAH DITERAPKAN saat proses keluar
             exit rejected_exit_code (default 3) -> ditolak tanpa efek
             exit lain / timeout / output cacat  -> ok=False, efek tidak dijamin nol

Jaminan keamanan:
- Tanpa shell. argv tetap ditentukan saat konstruksi (allowlist perintah);
  argv[0] wajib path absolut ke file executable (tanpa pencarian PATH).
  Satu-satunya argumen dinamis: `precondition_flag <rule_state>` (opsional,
  nama state divalidasi regex), padanan if_state di HttpJsonAdapter.
- Env proses anak minimal (PATH=/usr/bin:/bin, LC_ALL=C.UTF-8) + `env`
  eksplisit; env daemon (yang bisa berisi secret) TIDAK diwariskan.
  stdin=/dev/null, fd lain ditutup.
- Timeout NYATA total per perintah (spawn + output + exit). Saat habis,
  SELURUH grup proses dibunuh (SIGKILL; proses anak memakai sesi baru),
  termasuk cucu yang masih memegang pipa. Grup juga dibunuh setelah proses
  utama keluar normal, sehingga tidak ada proses latar tertinggal.
- Output dibatasi `max_output` byte per stream; lebih -> bunuh, unknown.
- stderr TIDAK pernah dimasukkan ke detail/facts (bisa berisi data sensitif);
  hanya panjangnya. facts stdout disaring seperti adapter HTTP.
- close() idempoten, membunuh perintah yang sedang berjalan agar thread
  kernel yang macet kembali; sesudahnya observe -> unknown(closed),
  act -> ok=False.

Waktu:
- captured_at = t_spawn - age_s (batas bawah konservatif: snapshot diambil
  setelah proses dimulai). Tidak pernah mundur; snapshot lebih tua dari
  observasi sebelumnya -> unknown(out_of_order).
- sent_at = saat proses aksi terlihat keluar (aksi pasti sudah diterapkan).
  Karena observe dan act berurutan lewat lock, observe berikutnya selalu
  dimulai setelah sent_at -> bukti kausal sah tanpa nomor versi.
Batas: satu perintah sekaligus per adapter; biaya spawn proses (puluhan ms
untuk interpreter Python) masuk ke setiap observasi — lihat BENCHMARK.md.
"""
from __future__ import annotations

import json
import math
import os
import re
import selectors
import signal
import subprocess
import threading
import time
from typing import Any, Iterable, Mapping, Sequence

from http_adapter import parse_state_payload
from kernel import Action, ActResult, Clock, Observation, RealClock
from playbook import UNKNOWN, loads_strict

MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
_STATE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DETAIL_MAX = 200


class _CmdError(Exception):
    def __init__(self, code: str, msg: str, *, started: bool):
        super().__init__(msg)
        self.code, self.msg, self.started = code, msg, started


def _short(s: Any) -> str:
    s = str(s)
    return s if len(s) <= _DETAIL_MAX else s[:_DETAIL_MAX] + "…"


def _check_argv(argv: Any, what: str) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence) or not argv:
        raise ValueError(f"{what}: argv wajib list string tidak kosong (bukan string shell)")
    if not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise ValueError(f"{what}: setiap elemen argv wajib string tanpa NUL")
    exe = argv[0]
    if not os.path.isabs(exe):
        raise ValueError(f"{what}: argv[0] wajib path absolut (tanpa pencarian PATH): {exe!r}")
    if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
        raise ValueError(f"{what}: argv[0] bukan file executable: {exe!r}")
    return tuple(argv)


class CliJsonAdapter:
    """Lihat docstring modul.

    status_argv : argv perintah status.
    action_argv : {nama_aksi: argv} = capabilities adapter.
    allowed_actions : subset yang boleh dijalankan (default semua).
    timeout_s   : batas waktu nyata per perintah; set < observe/act_timeout_s playbook.
    """

    def __init__(self, status_argv: Sequence[str], action_argv: Mapping[str, Sequence[str]], *,
                 allowed_actions: Iterable[str] | None = None, timeout_s: float = 0.5,
                 precondition_flag: str | None = "--if-state", rejected_exit_code: int = 3,
                 env: Mapping[str, str] | None = None, cwd: str | None = None,
                 max_output: int = MAX_OUTPUT_BYTES, clock: Clock | None = None):
        self.status_argv = _check_argv(status_argv, "status")
        self._actions: dict[str, tuple[str, ...]] = {}
        for name, argv in action_argv.items():
            if not isinstance(name, str) or not _STATE_RE.match(name):
                raise ValueError(f"nama aksi tidak valid: {name!r}")
            self._actions[name] = _check_argv(argv, f"aksi {name!r}")
        self._caps = frozenset(self._actions)
        allowed = self._caps if allowed_actions is None else frozenset(allowed_actions)
        if not allowed <= self._caps:
            raise ValueError(f"allowed_actions di luar action_argv: {sorted(allowed - self._caps)}")
        self.allowed = allowed
        if not (isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool)
                and math.isfinite(timeout_s) and timeout_s > 0):
            raise ValueError("timeout_s wajib angka > 0")
        self.timeout_s = float(timeout_s)
        if precondition_flag is not None and not re.match(r"^--?[A-Za-z0-9][A-Za-z0-9-]*$",
                                                          precondition_flag):
            raise ValueError(f"precondition_flag tidak valid: {precondition_flag!r}")
        self.precondition_flag = precondition_flag
        self.rejected_exit_code = int(rejected_exit_code)
        full_env = dict(DEFAULT_ENV)
        for k, v in (env or {}).items():
            if not (isinstance(k, str) and _ENV_KEY_RE.match(k) and isinstance(v, str)
                    and "\0" not in v):
                raise ValueError(f"env tidak valid: {k!r}")
            full_env[k] = v
        self._env = full_env
        if cwd is not None and not os.path.isdir(cwd):
            raise ValueError(f"cwd bukan direktori: {cwd!r}")
        self.cwd = cwd
        self.max_output = int(max_output)
        self.clock: Clock = clock or RealClock()

        self._lock = threading.Lock()          # satu perintah in-flight
        self._proc_lock = threading.Lock()     # melindungi _inflight & reaping
        self._inflight: subprocess.Popen | None = None
        self._closed = threading.Event()
        self._seq = 0
        self._watermark = -math.inf
        self._last_server_seq: int | None = None
        self.spawned = 0                       # jumlah proses yang pernah dijalankan

    # ---------------- kontrak adapter

    def capabilities(self) -> frozenset[str]:
        return self._caps

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def observe(self) -> Observation:
        with self._lock:
            self._seq += 1
            seq = self._seq
            t0 = self.clock.now()
            try:
                rc, out, err, ms = self._run(self.status_argv)
            except _CmdError as e:
                return self._unknown(seq, t0, e.code, e.msg)
            meta = {"exit": rc, "ms": ms, "stderr_bytes": len(err)}
            if rc != 0:
                return self._unknown(seq, t0, "exit_status", f"perintah status exit {rc}", **meta)
            try:
                payload = loads_strict(out.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                return self._unknown(seq, t0, "bad_json", f"JSON status tidak valid: {_short(e)}",
                                     **meta)
            parsed = parse_state_payload(payload)
            if isinstance(parsed, str):
                return self._unknown(seq, t0, "bad_payload", parsed, **meta)
            state, conf, server_seq, age, facts, detail = parsed
            if server_seq is not None and self._last_server_seq is not None \
                    and server_seq < self._last_server_seq:
                old, self._last_server_seq = self._last_server_seq, server_seq
                return self._unknown(seq, t0, "server_seq_regressed",
                                     f"seq status mundur {old} -> {server_seq}; "
                                     "kontinuitas state putus", **meta)
            captured = t0 - age
            if captured < self._watermark:
                return self._unknown(seq, t0, "out_of_order",
                                     f"snapshot (umur {age:.3f}s) lebih tua dari observasi "
                                     "sebelumnya", **meta)
            self._watermark = captured
            if server_seq is not None:
                self._last_server_seq = server_seq
            facts["cli"] = {**meta, "server_seq": server_seq, "age_s": age}
            return Observation(state=state, captured_at=captured, seq=seq, confidence=conf,
                               facts=facts, detail=detail)

    def act(self, action: Action) -> ActResult:
        with self._lock:
            name = action.name
            if self._closed.is_set():
                return ActResult(False, self.clock.now(), "adapter sudah ditutup; aksi tidak dijalankan")
            if name not in self.allowed:
                return ActResult(False, self.clock.now(),
                                 f"ditolak: {name!r} di luar allowlist adapter (tidak dijalankan)")
            argv = list(self._actions[name])
            if self.precondition_flag and action.rule_state:
                if not _STATE_RE.match(action.rule_state):
                    return ActResult(False, self.clock.now(),
                                     f"rule_state tidak valid {action.rule_state!r}; tidak dijalankan")
                argv += [self.precondition_flag, action.rule_state]
            try:
                rc, out, err, ms = self._run(argv)
            except _CmdError as e:
                tail = ("aksi MUNGKIN sudah diterapkan (efek tidak diketahui)" if e.started
                        else "aksi tidak dijalankan")
                return ActResult(False, self.clock.now(), f"{e.code}: {e.msg}; {tail}")
            t = self.clock.now()
            if rc == self.rejected_exit_code:
                return ActResult(False, t, f"exit {rc}: ditolak tanpa efek")
            if rc != 0:
                return ActResult(False, t, f"exit {rc}; efek tidak dijamin nol")
            try:
                payload = loads_strict(out.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = None
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                return ActResult(False, t, "exit 0 tanpa {\"ok\": true}; efek tidak diketahui")
            return ActResult(True, t, f"exit 0 dalam {ms} ms")

    def close(self) -> None:
        """Idempoten. Membunuh grup proses yang sedang berjalan."""
        self._closed.set()
        with self._proc_lock:
            p = self._inflight
            if p is not None and p.returncode is None:
                self._killpg(p)

    def __enter__(self) -> "CliJsonAdapter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------- internal

    def _unknown(self, seq: int, t0: float, code: str, msg: str, **extra: Any) -> Observation:
        captured = max(t0, self._watermark)
        self._watermark = captured
        return Observation(state=UNKNOWN, captured_at=captured, seq=seq, confidence=0.0,
                           facts={"error": code, **extra}, detail=_short(msg))

    @staticmethod
    def _killpg(p: subprocess.Popen) -> None:
        # Hanya dipanggil sebelum proses di-reap (PID/PGID belum bisa dipakai ulang).
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _run(self, argv: Sequence[str]) -> tuple[int, bytes, bytes, float]:
        """Jalankan argv dengan tenggat total. (exit, stdout, stderr, ms) atau _CmdError."""
        if self._closed.is_set():
            raise _CmdError("closed", "adapter sudah ditutup", started=False)
        start = time.monotonic()
        deadline = start + self.timeout_s
        try:
            p = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=self._env, cwd=self.cwd,
                                 close_fds=True, start_new_session=True, shell=False)
        except OSError as e:
            raise _CmdError("spawn", f"gagal menjalankan perintah: {type(e).__name__}",
                            started=False) from None
        self.spawned += 1
        with self._proc_lock:
            self._inflight = p
            if self._closed.is_set():
                self._killpg(p)
        failure: _CmdError | None = None
        bufs = {p.stdout: bytearray(), p.stderr: bytearray()}
        try:
            with selectors.DefaultSelector() as sel:
                for f in bufs:
                    sel.register(f, selectors.EVENT_READ)
                while sel.get_map() and failure is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        failure = _CmdError("timeout", f"perintah > {self.timeout_s}s (waktu "
                                            "nyata); grup proses dibunuh", started=True)
                        break
                    for key, _ in sel.select(remaining):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            sel.unregister(key.fileobj)
                            continue
                        buf = bufs[key.fileobj]
                        buf += chunk
                        if len(buf) > self.max_output:
                            failure = _CmdError("too_large", f"output > {self.max_output} byte; "
                                                "grup proses dibunuh", started=True)
                            break
            if failure is None:
                # Pipa EOF; tunggu exit TANPA reap (WNOWAIT) agar PGID tetap aman dibunuh.
                pause = 0.0002
                while True:
                    info = os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    if info is not None:
                        break
                    if time.monotonic() >= deadline:
                        failure = _CmdError("timeout", f"proses tidak keluar dalam "
                                            f"{self.timeout_s}s; grup proses dibunuh",
                                            started=True)
                        break
                    time.sleep(pause)
                    pause = min(pause * 2, 0.005)
        finally:
            with self._proc_lock:
                self._killpg(p)    # bunuh sisa grup (cucu latar) / proses yang macet
                rc = p.wait()
                self._inflight = None
            for f in bufs:
                f.close()
        ms = round((time.monotonic() - start) * 1000, 3)
        if self._closed.is_set() and (failure is not None or rc < 0):
            raise _CmdError("closed", "adapter ditutup saat perintah berjalan", started=True)
        if failure is not None:
            raise failure
        return rc, bytes(bufs[p.stdout]), bytes(bufs[p.stderr]), ms
