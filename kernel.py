"""Kernel perantara live global untuk Muse (tahap 1).

Loop: amati -> kenali state -> jalankan aksi playbook yang disetujui ->
verifikasi transisi secara kausal -> ulangi. Supervisor (Muse) hanya
dipanggil lewat eskalasi. Kernel tidak tahu apa pun soal lingkungan;
adapter (Android/scrcpy, browser, desktop, API/CLI, game stream) cukup
memenuhi kontrak `Adapter` di bawah.

Keputusan desain penting (alasan lengkap di ARSITEKTUR.md):

- Semua waktu dibaca dari `Clock` yang bisa disuntik. Adapter WAJIB memakai
  jam yang sama untuk `captured_at` / `sent_at`. Test memakai `FakeClock`
  sehingga deterministik dan cepat.
- Kausalitas: observasi hanya boleh menjadi bukti transisi bila
  `captured_at >= sent_at` aksi terakhir. Frame lama yang tiba terlambat
  tidak pernah "memverifikasi" aksi.
- Batas waktu observe()/act() ditegakkan dengan thread dan diukur dalam
  waktu NYATA (thread Python tidak bisa dibunuh). Panggilan yang macet
  membuat executor berstatus "wedged": run berikutnya langsung eskalasi
  sampai panggilan itu benar-benar kembali, supaya adapter tidak pernah
  dipanggil bersamaan.
- Tidak ada tebakan: state tak dikenal, keyakinan rendah, state sensitif,
  state dikenal yang tidak diharapkan, exception, act ok=False, observasi
  basi/cacat -> berhenti dan eskalasi dengan paket konteks.
- Retry hanya untuk rule `retry_safe`, hanya bila bukti kausal menunjukkan
  state TIDAK berubah, dan penghitungnya lokal per eksekusi rule (reset
  setelah sukses).

Batas jujur tahap 1: urutan aksi dalam satu rule (`do` berisi >1 aksi)
dikirim tanpa verifikasi di antaranya; hanya hasil akhirnya yang
diverifikasi. Batas waktu observe/act tidak memakai jam suntikan.
"""
from __future__ import annotations

import heapq
import math
import threading
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from playbook import UNKNOWN, Playbook, PlaybookError, Rule, validate

# Batas kedalaman interrupt bersarang (popup di atas popup di atas rule).
MAX_INTERRUPT_DEPTH = 2
# Teks bebas dari adapter dipotong agar log tetap ringkas.
_DETAIL_MAX = 200
# Jeda minimum agar loop FakeClock selalu maju walau sisa waktu ~0.
_MIN_SLEEP_S = 1e-6


# --------------------------------------------------------------------------
# Jam

class Clock(Protocol):
    def now(self) -> float: ...
    def sleep(self, seconds: float, stop: threading.Event | None = None) -> None: ...


class RealClock:
    """Jam monotonik nyata. sleep() bangun lebih awal bila stop diset."""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float, stop: threading.Event | None = None) -> None:
        if seconds <= 0:
            return
        if stop is not None:
            stop.wait(seconds)
        else:
            time.sleep(seconds)


class FakeClock:
    """Jam virtual untuk test: waktu hanya maju lewat sleep()/advance().

    call_at(t, fn) menjadwalkan callback (mis. set stop event) yang dijalankan
    saat waktu virtual melewati t.
    """

    def __init__(self, start: float = 1000.0):
        self._t = float(start)
        self._lock = threading.Lock()
        self._timers: list[tuple[float, int, Callable[[], None]]] = []
        self._n = 0

    def now(self) -> float:
        with self._lock:
            return self._t

    def call_at(self, t: float, fn: Callable[[], None]) -> None:
        with self._lock:
            self._n += 1
            heapq.heappush(self._timers, (float(t), self._n, fn))

    def advance(self, seconds: float, stop: threading.Event | None = None) -> None:
        with self._lock:
            target = self._t + max(0.0, seconds)
        while True:
            with self._lock:
                if not self._timers or self._timers[0][0] > target:
                    self._t = max(self._t, target)
                    return
                t, _, fn = heapq.heappop(self._timers)
                self._t = max(self._t, t)
            fn()  # di luar lock: fn boleh memanggil now()
            if stop is not None and stop.is_set():
                return

    def sleep(self, seconds: float, stop: threading.Event | None = None) -> None:
        if stop is not None and stop.is_set():
            return
        self.advance(seconds, stop)


# --------------------------------------------------------------------------
# Kontrak data

@dataclass(frozen=True)
class Observation:
    """Satu observasi dari adapter.

    state       : label semantik (mis. "loading"); "unknown" bila tak terklasifikasi.
    captured_at : waktu (jam kernel) data mentah DITANGKAP, bukan waktu dikirim.
                  Wajib; jangan pernah memalsukan nilai segar untuk data lama.
    seq         : nomor urut observasi adapter, tidak boleh mundur.
    confidence  : keyakinan klasifikasi di [0, 1].
    facts       : fakta terstruktur ringkas untuk supervisor (read-only).
                  Adapter dilarang menaruh kredensial/secret di sini.
    """
    state: str
    captured_at: float
    seq: int
    confidence: float = 1.0
    facts: Mapping[str, Any] = field(default_factory=dict)
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "facts", MappingProxyType(dict(self.facts)))


@dataclass(frozen=True)
class Action:
    """Satu aksi atomik yang diminta kernel dari adapter."""
    name: str
    rule_state: str = ""   # state rule asal, konteks untuk penjaga di adapter
    attempt: int = 1


@dataclass(frozen=True)
class ActResult:
    """Hasil act(). sent_at = waktu (jam kernel) aksi benar-benar dikirim."""
    ok: bool
    sent_at: float
    detail: str = ""


@runtime_checkable
class Adapter(Protocol):
    def capabilities(self) -> frozenset[str]: ...
    def observe(self) -> Observation: ...
    def act(self, action: Action) -> ActResult: ...


@dataclass(frozen=True)
class Transition:
    from_state: str
    actions: tuple[str, ...]     # aksi rule yang menyebabkan transisi (kosong = tunggu)
    to_state: str
    kind: str                    # "aksi" | "tunggu" | "interrupt"
    attempt: int
    via: tuple[str, ...] = ()    # interrupt yang ditangani selama verifikasi
    at_s: float = 0.0            # relatif terhadap awal run


@dataclass
class RunResult:
    """Hasil satu run. Untuk eskalasi, ini sekaligus paket konteks supervisor."""
    status: str                  # "goal" | "escalate" | "stopped"
    code: str                    # kode mesin, mis. "stale", "sensitive", "no_transition"
    reason: str                  # penjelasan manusiawi
    playbook: str
    state: str | None            # state observasi terakhir
    rule_state: str | None       # rule yang sedang berjalan saat berhenti
    last_action: str | None      # aksi terakhir yang DIKIRIM (atau sedang dikirim)
    last_action_ok: bool | None  # None = tidak diketahui (macet/exception)
    last_observation: Observation | None
    available_actions: tuple[str, ...]
    transitions: list[Transition]
    events: list[dict]
    steps: int
    observations: int
    elapsed_s: float

    @property
    def ok(self) -> bool:
        return self.status == "goal"

    def log_lines(self) -> list[str]:
        out = []
        for e in self.events:
            rest = " ".join(f"{k}={v}" for k, v in e.items() if k not in ("t", "ev"))
            out.append(f"[{e['t']:7.3f}s] {e['ev']:<12} {rest}".rstrip())
        return out


class _Halt(Exception):
    def __init__(self, status: str, code: str, reason: str):
        super().__init__(reason)
        self.status, self.code, self.reason = status, code, reason


@dataclass
class _RunState:
    t0: float
    stop: threading.Event | None
    events: list[dict] = field(default_factory=list)
    transitions: list[Transition] = field(default_factory=list)
    visits: dict[str, int] = field(default_factory=dict)
    steps: int = 0
    observations: int = 0
    last_obs: Observation | None = None
    last_logged_state: str | None = None
    last_action: str | None = None
    last_action_ok: bool | None = None
    unknown_since: float | None = None
    rule_stack: list[str] = field(default_factory=list)


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _short(s: Any) -> str:
    s = str(s)
    return s if len(s) <= _DETAIL_MAX else s[:_DETAIL_MAX] + "…"


def _obs_problem(o: Observation) -> str | None:
    if not isinstance(o.state, str) or not o.state.strip():
        return "state wajib string tidak kosong"
    if not _finite(o.captured_at):
        return "captured_at wajib angka hingga"
    if not isinstance(o.seq, int) or isinstance(o.seq, bool) or o.seq < 0:
        return "seq wajib bilangan bulat >= 0"
    if not _finite(o.confidence) or not 0 <= o.confidence <= 1:
        return "confidence wajib di [0, 1]"
    if not isinstance(o.detail, str):
        return "detail wajib string"
    return None


# --------------------------------------------------------------------------
# Executor

class Executor:
    """Loop observasi -> aksi -> verifikasi dengan watchdog.

    Satu Executor = satu adapter + satu playbook tervalidasi. run() boleh
    dipanggil berulang (log bersih per run), tetapi tidak bersamaan.
    """

    def __init__(self, adapter: Adapter, playbook: Playbook, *, clock: Clock | None = None,
                 on_event: Callable[[dict], None] | None = None):
        """on_event: dipanggil sinkron (di thread run) untuk setiap event log
        segera saat terjadi — dipakai daemon untuk stream event live.
        Exception di callback ditelan: pengamat tidak boleh mengubah jalannya run."""
        if not isinstance(playbook, Playbook):
            raise TypeError("playbook wajib objek Playbook (pakai playbook.load_playbook)")
        if not callable(getattr(adapter, "capabilities", None)):
            raise TypeError("adapter wajib menyediakan capabilities()")
        errors = validate(playbook, frozenset(adapter.capabilities()))
        if errors:
            raise PlaybookError(errors)
        self.adapter = adapter
        self.playbook = playbook
        self.clock: Clock = clock or RealClock()
        self.on_event = on_event
        self._lock = threading.Lock()
        self._wedged: tuple[str, threading.Thread] | None = None
        self._r: _RunState | None = None

    # ---------------- API publik

    def run(self, stop: threading.Event | None = None) -> RunResult:
        """Jalankan sampai goal, eskalasi, atau stop. Tidak pernah melempar
        exception adapter; semuanya dikonversi jadi eskalasi."""
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("Executor.run() sedang berjalan; tidak boleh paralel")
        try:
            self._r = _RunState(t0=self.clock.now(), stop=stop)
            self._ev("mulai", playbook=self.playbook.name, version=self.playbook.version)
            try:
                self._check_wedged()
                self._loop()
            except _Halt as h:
                return self._finish(h)
            raise AssertionError("loop executor berakhir tanpa status")  # pragma: no cover
        finally:
            self._r = None
            self._lock.release()

    # ---------------- loop utama

    def _loop(self) -> None:
        pb = self.playbook
        obs = self._observe()
        first_known = True
        while True:
            self._guard()
            kind, code, why = self._recognize(obs)
            if kind == "unknown":
                self._tolerate_unknown(obs, code, why)
                self._sleep(pb.limits.poll_s)
                obs = self._observe()
                continue
            if first_known:
                first_known = False
                allowed_start = pb.initial | pb.interrupts | pb.goal
                if pb.initial and obs.state not in allowed_start:
                    raise _Halt("escalate", "initial_unexpected",
                                f"state awal {obs.state!r} bukan initial playbook "
                                f"{sorted(pb.initial)}")
            if kind == "goal":
                raise _Halt("goal", "goal", f"goal tercapai: {obs.state} "
                            f"(confidence {obs.confidence:.2f})")
            obs = self._execute(pb.rules[obs.state], obs, depth=0)

    def _execute(self, rule: Rule, obs: Observation, depth: int) -> Observation:
        """Jalankan satu rule dari observasi `obs`; kembalikan observasi kausal
        yang memverifikasi transisinya. Gagal -> _Halt."""
        r, lim = self._r, self.playbook.limits
        if depth > MAX_INTERRUPT_DEPTH:
            raise _Halt("escalate", "interrupt_depth",
                        f"interrupt bersarang lebih dari {MAX_INTERRUPT_DEPTH} lapis di {rule.state!r}")
        r.steps += 1
        if r.steps > lim.max_steps:
            raise _Halt("escalate", "max_steps", f"batas langkah {lim.max_steps} tercapai")
        visits = r.visits.get(rule.state, 0) + 1
        r.visits[rule.state] = visits
        cap = rule.max_visits if rule.max_visits is not None else lim.max_visits
        if visits > cap:
            raise _Halt("escalate", "max_visits",
                        f"state {rule.state!r} dikunjungi {visits}x > max_visits={cap} (kemungkinan loop)")
        r.rule_stack.append(rule.state)

        if rule.is_wait:
            self._ev("tunggu", state=rule.state, max_wait_s=rule.max_wait_s)
            outcome, last = self._await(rule, obs, since=obs.captured_at,
                                        budget=rule.max_wait_s, depth=depth, attempt=1)
            if outcome != "done":
                raise _Halt("escalate", "wait_exceeded",
                            f"menunggu di {rule.state!r} melewati max_wait_s={rule.max_wait_s}s "
                            f"tanpa transisi ke {list(rule.expect)}")
            r.rule_stack.pop()
            return last

        retries_allowed = rule.retry if rule.retry_safe else 0
        base, attempt = obs, 1
        while True:
            sent_at = self._send(rule, base, attempt)
            outcome, last = self._await(rule, base, since=sent_at,
                                        budget=rule.timeout_s, depth=depth, attempt=attempt)
            if outcome == "done":
                r.rule_stack.pop()
                return last
            if last is None:
                raise _Halt("escalate", "no_post_action_observation",
                            f"tidak ada observasi setelah aksi {list(rule.do)} dalam "
                            f"{rule.timeout_s}s; efek aksi tidak bisa diverifikasi")
            if attempt > retries_allowed:
                extra = f" setelah {retries_allowed} retry" if retries_allowed else ""
                raise _Halt("escalate", "no_transition",
                            f"aksi {list(rule.do)} tidak mengubah state {rule.state!r}{extra} "
                            f"(timeout {rule.timeout_s}s per percobaan)")
            self._ev("retry", state=rule.state, attempt=attempt + 1, of=retries_allowed + 1)
            base, attempt = last, attempt + 1

    def _send(self, rule: Rule, base: Observation, attempt: int) -> float:
        """Kirim semua aksi rule; kembalikan sent_at aksi terakhir."""
        r, lim, pb = self._r, self.playbook.limits, self.playbook
        last_sent = None
        for name in rule.do:
            self._guard()
            if name not in pb.allowed_actions:  # pertahanan berlapis; validator sudah cek
                raise _Halt("escalate", "not_allowed", f"aksi {name!r} di luar allowed_actions")
            before = self.clock.now()
            age = before - base.captured_at
            if age > lim.stale_after_s:
                raise _Halt("escalate", "stale",
                            f"observasi dasar {rule.state!r} sudah {age:.3f}s "
                            f"(> {lim.stale_after_s}s) saat akan mengirim {name!r}")
            r.last_action, r.last_action_ok = name, None
            res = self._call(self.adapter.act, (Action(name, rule.state, attempt),),
                             lim.act_timeout_s, "act")
            after = self.clock.now()
            if not isinstance(res, ActResult):
                raise _Halt("escalate", "bad_act_result",
                            f"act({name!r}) mengembalikan {type(res).__name__}, bukan ActResult")
            if not res.ok:
                r.last_action_ok = False
                raise _Halt("escalate", "act_failed",
                            f"act({name!r}) gagal/ditolak adapter: {_short(res.detail)}")
            if not _finite(res.sent_at) or not before <= res.sent_at <= after:
                raise _Halt("escalate", "bad_act_result",
                            f"act({name!r}) sent_at={res.sent_at!r} di luar jendela panggilan "
                            f"[{before}, {after}]; kausalitas tidak bisa dijamin")
            r.last_action_ok = True
            self._ev("aksi", action=name, rule=rule.state, attempt=attempt)
            last_sent = res.sent_at
        return last_sent

    def _await(self, rule: Rule, base: Observation, *, since: float, budget: float,
               depth: int, attempt: int) -> tuple[str, Observation | None]:
        """Tunggu bukti kausal transisi rule. Kembalikan ("done", obs) atau
        ("timeout", observasi kausal terakhir yang masih di state rule / None)."""
        pb, lim = self.playbook, self.playbook.limits
        deadline = self.clock.now() + budget
        last_same: Observation | None = None
        last_unknown: tuple[str, str] | None = None
        via: list[str] = []
        pending: Observation | None = None
        while True:
            self._guard()
            if pending is not None:
                obs, pending = pending, None
            else:
                obs = self._observe()
            if obs.captured_at < since:
                # Ditangkap sebelum aksi terkirim: bukan bukti. Tetapi bila frame
                # pra-aksi yang lebih baru dari dasar keputusan sudah berbeda,
                # aksi dikirim atas state yang sudah usang -> race.
                if obs.seq > base.seq and obs.state != rule.state:
                    raise _Halt("escalate", "race_before_act",
                                f"state berubah ke {obs.state!r} sebelum aksi {list(rule.do)} "
                                f"terkirim; aksi mungkin mengenai layar/state yang salah")
            else:
                kind, code, why = self._judge(rule, obs)
                if kind == "done":
                    self._record(rule, obs, attempt, via)
                    return "done", obs
                if kind == "same":
                    last_same, last_unknown = obs, None
                elif kind == "interrupt":
                    last_unknown = None
                    t_in = self.clock.now()
                    self._ev("interrupt", state=obs.state, during=rule.state)
                    pending = self._execute(pb.rules[obs.state], obs, depth + 1)
                    via.append(obs.state)
                    deadline += self.clock.now() - t_in  # waktu interrupt tidak memakan jatah rule
                    continue
                else:
                    last_unknown = (code, why)
                    self._tolerate_unknown(obs, code, why)
            now = self.clock.now()
            if now >= deadline:
                if last_unknown is not None:
                    raise _Halt("escalate", last_unknown[0], last_unknown[1])
                return "timeout", last_same
            self._sleep(min(lim.poll_s, deadline - now))

    # ---------------- pengenalan state

    def _recognize(self, obs: Observation) -> tuple[str, str, str]:
        """("goal"|"rule"|"unknown", code, alasan). State sensitif -> _Halt."""
        pb, s = self.playbook, obs.state
        if s in pb.sensitive:
            raise _Halt("escalate", "sensitive",
                        f"state sensitif {s!r} (confidence {obs.confidence:.2f}): "
                        "wajib keputusan supervisor/pengguna")
        if s == UNKNOWN or (s not in pb.rules and s not in pb.goal):
            return "unknown", "unknown_state", f"state tak dikenal: {s!r}"
        need = pb.min_confidence_for(s)
        if obs.confidence < need:
            return "unknown", "low_confidence", \
                f"keyakinan rendah untuk {s!r}: {obs.confidence:.2f} < {need:.2f}"
        self._r.unknown_since = None
        return ("goal" if s in pb.goal else "rule"), "", ""

    def _judge(self, rule: Rule, obs: Observation) -> tuple[str, str, str]:
        """Nilai observasi kausal terhadap rule yang sedang diverifikasi:
        done | same | interrupt | unknown. State dikenal tak diharapkan -> _Halt."""
        kind, code, why = self._recognize(obs)
        if kind == "unknown":
            return kind, code, why
        s = obs.state
        if s == rule.state:
            return "same", "", ""
        if not rule.expect or s in rule.expect:  # expect kosong hanya untuk interrupt
            return "done", "", ""
        if s in self.playbook.interrupts:
            return "interrupt", "", ""
        raise _Halt("escalate", "unexpected_state",
                    f"state {s!r} dikenal tetapi tidak diharapkan setelah rule {rule.state!r} "
                    f"(expect {list(rule.expect)})")

    def _tolerate_unknown(self, obs: Observation, code: str, why: str) -> None:
        r, grace = self._r, self.playbook.limits.unknown_grace_s
        now = self.clock.now()
        if r.unknown_since is None:
            r.unknown_since = now
            self._ev("tak_dikenal", state=obs.state, conf=round(obs.confidence, 3), code=code)
        if now - r.unknown_since >= grace:
            suffix = f" (bertahan >= unknown_grace_s={grace}s)" if grace > 0 else ""
            raise _Halt("escalate", code, why + suffix)

    # ---------------- adapter I/O

    def _observe(self) -> Observation:
        r, lim = self._r, self.playbook.limits
        self._guard()
        obs = self._call(self.adapter.observe, (), lim.observe_timeout_s, "observe")
        now = self.clock.now()
        r.observations += 1
        if not isinstance(obs, Observation):
            raise _Halt("escalate", "bad_observation",
                        f"observe() mengembalikan {type(obs).__name__}, bukan Observation")
        prev, r.last_obs = r.last_obs, obs
        problem = _obs_problem(obs)
        if problem:
            raise _Halt("escalate", "bad_observation", f"observasi cacat: {problem}")
        if obs.captured_at > now:
            raise _Halt("escalate", "bad_observation",
                        f"captured_at {obs.captured_at} di masa depan (now {now}); "
                        "adapter wajib memakai jam yang sama dengan kernel")
        if prev is not None:
            if obs.seq < prev.seq:
                raise _Halt("escalate", "bad_observation", f"seq mundur {prev.seq} -> {obs.seq}")
            if obs.captured_at < prev.captured_at:
                raise _Halt("escalate", "bad_observation", "captured_at mundur")
            if obs.seq == prev.seq and (obs.captured_at != prev.captured_at
                                        or obs.state != prev.state):
                raise _Halt("escalate", "bad_observation", f"seq {obs.seq} sama tetapi isi berbeda")
        age = now - obs.captured_at
        if age > lim.stale_after_s:
            raise _Halt("escalate", "stale",
                        f"observasi basi: umur {age:.3f}s > stale_after_s={lim.stale_after_s}s")
        if obs.state != r.last_logged_state:
            r.last_logged_state = obs.state
            self._ev("observasi", state=obs.state, conf=round(obs.confidence, 3), seq=obs.seq)
        return obs

    def _call(self, fn: Callable, args: tuple, timeout: float, what: str) -> Any:
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                box["v"] = fn(*args)
            except BaseException as e:  # noqa: BLE001 - semua dikonversi jadi eskalasi
                box["e"] = e

        th = threading.Thread(target=target, daemon=True, name=f"adapter-{what}")
        th.start()
        th.join(timeout)
        if th.is_alive():
            self._wedged = (what, th)
            extra = " Aksi mungkin tetap terjadi belakangan." if what == "act" else ""
            raise _Halt("escalate", "wedged",
                        f"{what}() macet > {timeout}s (waktu nyata); adapter ditandai macet.{extra}")
        if "e" in box:
            e = box["e"]
            raise _Halt("escalate", f"{what}_error",
                        f"{what}() melempar {type(e).__name__}: {_short(e)}")
        return box["v"]

    def _check_wedged(self) -> None:
        if self._wedged is None:
            return
        what, th = self._wedged
        if th.is_alive():
            raise _Halt("escalate", "wedged",
                        f"adapter masih macet sejak run sebelumnya ({what}() belum kembali)")
        self._wedged = None
        self._ev("pulih", info=f"panggilan {what}() yang macet sudah kembali")

    # ---------------- utilitas

    def _guard(self) -> None:
        r = self._r
        if r.stop is not None and r.stop.is_set():
            raise _Halt("stopped", "stopped", "dihentikan oleh supervisor (stop event)")
        elapsed = self.clock.now() - r.t0
        if elapsed >= self.playbook.limits.deadline_s:
            raise _Halt("escalate", "deadline",
                        f"deadline total {self.playbook.limits.deadline_s}s terlampaui")

    def _sleep(self, seconds: float) -> None:
        r = self._r
        remaining = r.t0 + self.playbook.limits.deadline_s - self.clock.now()
        s = min(seconds, remaining)
        if s <= 0:
            return  # _guard berikutnya yang menghentikan
        self.clock.sleep(max(s, _MIN_SLEEP_S), r.stop)

    def _record(self, rule: Rule, obs: Observation, attempt: int, via: list[str]) -> None:
        r = self._r
        if rule.is_wait and rule.state not in self.playbook.interrupts:
            kind = "tunggu"
        elif rule.state in self.playbook.interrupts:
            kind = "interrupt"
        else:
            kind = "aksi"
        t = Transition(from_state=rule.state, actions=rule.do, to_state=obs.state, kind=kind,
                       attempt=attempt, via=tuple(via), at_s=self.clock.now() - r.t0)
        r.transitions.append(t)
        self._ev("transisi", dari=rule.state, ke=obs.state, jenis=kind,
                 **({"via": ",".join(via)} if via else {}))

    def _ev(self, kind: str, **data: Any) -> None:
        r = self._r
        e = {"t": round(self.clock.now() - r.t0, 4), "ev": kind, **data}
        r.events.append(e)
        if self.on_event is not None:
            try:
                self.on_event(dict(e))
            except Exception:  # noqa: BLE001 - pengamat tidak boleh menggagalkan run
                pass

    def _finish(self, h: _Halt) -> RunResult:
        r, pb = self._r, self.playbook
        obs = r.last_obs
        state = obs.state if obs is not None else None
        rule = pb.rules.get(state) if state is not None else None
        available = rule.do if rule is not None and state not in pb.sensitive else ()
        self._ev("selesai" if h.status == "goal" else h.status, code=h.code, reason=h.reason)
        return RunResult(
            status=h.status, code=h.code, reason=h.reason, playbook=pb.name,
            state=state, rule_state=r.rule_stack[-1] if r.rule_stack else None,
            last_action=r.last_action, last_action_ok=r.last_action_ok,
            last_observation=obs, available_actions=tuple(available),
            transitions=list(r.transitions), events=list(r.events),
            steps=r.steps, observations=r.observations,
            elapsed_s=self.clock.now() - r.t0,
        )
