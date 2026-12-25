"""Daemon perantara live: API HTTP/JSON lewat Unix socket (stdlib saja).

    python3 daemon.py [--socket PATH] [--state-dir DIR] [--playbook-root DIR]
                      [--cli-root DIR] [--lease-dir DIR] [--fsync]
    -> mencetak "READY <socket>" ke stdout lalu melayani sampai SIGTERM/SIGINT.

Endpoint (HTTP/1.0, satu request per koneksi, body JSON maks 64 KiB):

    GET  /status
    GET  /events?since=<seq>&wait=<detik>&limit=<n>
         long-poll: kembali segera bila ada event seq > since, atau setelah
         wait detik (maks 30) dengan daftar kosong. Kursor berikutnya = "next".
         "truncated": true bila sebagian event sudah keluar dari ring buffer
         (baca events.jsonl untuk riwayat lengkap).
    GET  /runs[?limit=n]            ringkasan run terbaru
    GET  /runs/<id>                 rekaman lengkap satu run
    POST /runs  {"playbook": "<path relatif ke playbook-root>",
                 "adapter": {"type": "sim"|"http"|"cli"|"browser", ...}}
    POST /runs/<id>/stop
    GET  /escalations[?all=1]       default hanya yang terbuka
    GET  /attention[?wait=<detik>]  ringkasan level-triggered untuk supervisor:
         eskalasi terbuka terurut prioritas lalu usia + ringkasan run aktif;
         long-poll sampai ada yang butuh keputusan atau wait habis
    POST /escalations/<id>/resolve  {"abort": true|false, "note"?: str}

Spesifikasi adapter (tidak ada argv/URL/aksi bebas dari klien):
    sim  : {"scenario": happy|popup|unknown|sensitive|noop, "target"?: "sim:<nama>",
            "loading_s"?: (0, 60], "initial"?: state}
    http : {"base_url": "http://127.0.0.1:<port>", "actions": "fixture_job",
            "timeout_s"?: float}       (loopback saja, ditegakkan HttpJsonAdapter)
    cli  : {"profile": "fixture_job", "state_file": "<path di bawah cli-root>",
            "timeout_s"?: float}
    browser : {"profile": "fixture_web", "base_url": "http://127.0.0.1:<port>/[v/<varian>/]",
               "timeout_s"?: (0, 1.5]}
           state_rules + aksi + allowlist origin datang dari registry kode
           (BROWSER_PROFILES), bukan dari klien. base_url wajib http, IP loopback
           literal (127.0.0.1 / ::1), port eksplisit, path sesuai profil, tanpa
           query/fragment/kredensial. Target lease = "browser:<profil>:<host>:<port>"
           (satu run per origin fixture). Chromium baru dijalankan di thread run
           SETELAH lease didapat (event adapter_started / adapter_start_failed).

Jaminan (masing-masing punya test di test_daemon.py):
- Log JSONL append-only `events.jsonl`: setiap event punya seq global
  naik +1, ts (wall), mono, type, run_id, playbook_sha256. Ditulis + flush
  per event (fsync opsional --fsync). Baris rusak dilewati saat memuat, tidak
  ditimpa. Ring buffer di memori untuk /events.
- Playbook di-hash (sha256) dari byte yang SAMA dengan yang di-parse; path
  wajib di dalam playbook-root.
- Satu run aktif per target: lease di memori + flock pada file di lease-dir
  (juga menolak daemon lain yang berbagi lease-dir). Target dari run yang
  berakhir eskalasi TETAP DITAHAN sampai eskalasinya di-resolve: supervisor
  wajib melihat dulu sebelum target dipakai lagi.
- Restart: run yang tercatat "running" ditandai aborted (code daemon_restart)
  dan dibuka eskalasi untuknya; TIDAK pernah dilanjutkan otomatis.
- Resolve tidak melanjutkan apa pun (kernel tidak punya resume): keduanya
  melepas target; abort=true menandai run.status = "aborted".
- Socket 0600 (chmod sebelum listen, jadi tidak ada jendela koneksi),
  direktori induk wajib milik uid ini dan tidak bisa ditulis orang lain,
  peer dicek SO_PEERCRED (uid sama). Satu daemon per state-dir (flock).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

import demo
import fixture_cli
from adapters import SimulatedAdapter
from bridge_policy import redact_notification, validate_diagnosis
from browser_adapter import BrowserAdapter, BrowserStartError, sweep_stale_profiles
from cli_adapter import CliJsonAdapter
from fixture_server import JOB_ACTIONS
from fixture_web import FIXTURE_WEB_ACTIONS, FIXTURE_WEB_STATE_RULES
from http_adapter import HttpJsonAdapter, sanitize_facts
from kernel import Executor, RealClock, RunResult
from playbook import PlaybookError, loads_strict, parse_playbook

PROJECT = Path(__file__).resolve().parent
VERSION = "tahap4"
MAX_BODY = 64 * 1024
MAX_WAIT_S = 30.0
RING_SIZE = 2000
_ID_RE = re.compile(r"^(run|esc)-[0-9a-f]{12}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
HTTP_ACTION_PRESETS: dict[str, Mapping[str, Mapping[str, Any]]] = {"fixture_job": JOB_ACTIONS}
SIM_SCENARIOS = ("happy", "popup", "unknown", "sensitive", "noop")
# Registry profil browser: konfigurasi adapter di-review sebagai kode, bukan dari klien.
BROWSER_PROFILES: dict[str, Mapping[str, Any]] = {
    "fixture_web": {"state_rules": FIXTURE_WEB_STATE_RULES, "actions": FIXTURE_WEB_ACTIONS,
                    "path_re": re.compile(r"^/(v/[a-z_]{1,20}(,[a-z_]{1,20}){0,5}/)?$")},
}


def default_socket_path() -> str:
    if os.environ.get("LIVE_EXECUTOR_SOCKET"):
        return os.environ["LIVE_EXECUTOR_SOCKET"]
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/live-executor-{os.getuid()}"
    sub = "live-executor" if os.environ.get("XDG_RUNTIME_DIR") else ""
    return str(Path(base, sub, "daemon.sock"))


def default_state_dir() -> str:
    if os.environ.get("LIVE_EXECUTOR_STATE"):
        return os.environ["LIVE_EXECUTOR_STATE"]
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return str(Path(base, "live-executor"))


class RequestError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status, self.msg = status, msg


# --------------------------------------------------------------------------
# Log event: JSONL append-only + ring buffer + long-poll

class EventLog:
    def __init__(self, path: Path, ring_size: int = RING_SIZE, fsync: bool = False):
        self.path, self.fsync = path, fsync
        self.cond = threading.Condition(threading.Lock())
        self.ring: deque[dict] = deque(maxlen=ring_size)
        self.head = 0
        self.closed = False
        self.dropped = 0
        self.loaded: list[dict] = []
        self.skipped_lines = 0
        self._load()
        self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        if path.stat().st_size and not self._ends_with_newline():
            os.write(self._fd, b"\n")  # baris terakhir terpotong (crash): mulai baris baru

    def _ends_with_newline(self) -> bool:
        with open(self.path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b"\n"

    def _load(self) -> None:
        if not self.path.exists():
            return
        for line in self.path.read_bytes().split(b"\n"):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
                ok = isinstance(e, dict) and isinstance(e.get("seq"), int) and e["seq"] > self.head
            except ValueError:
                ok = False
            if not ok:
                self.skipped_lines += 1
                continue
            self.head = e["seq"]
            self.loaded.append(e)
            self.ring.append(e)

    def append(self, type_: str, run_id: str | None = None, sha: str | None = None,
               **data: Any) -> dict:
        # Batas tulis: notifikasi/diagnosis mentah tidak pernah masuk
        # JSONL. Notifikasi memakai allowlist key+package; diagnosis
        # memakai skema allowlist dan key asing diganti penanda redaksi.
        if "notifications" in data:
            data["notifications"] = {"redacted": True,
                                      "reason": "use_notification_allowlist"}
        if "notification" in data:
            allowed = data.pop("notification_allowed_packages", ())
            if isinstance(data["notification"], Mapping):
                data["notification"] = redact_notification(
                    data["notification"], allowed_packages=allowed)
            else:
                data["notification"] = {"redacted": True,
                                         "reason": "non_mapping"}
        if "diagnosis" in data:
            if isinstance(data["diagnosis"], Mapping):
                try:
                    data["diagnosis"] = validate_diagnosis(data["diagnosis"])
                except ValueError:
                    data["diagnosis"] = {
                        "redacted": True,
                        "reason": "diagnosis_schema_rejected"}
            else:
                data["diagnosis"] = {"redacted": True,
                                      "reason": "non_mapping"}
        with self.cond:
            if self.closed:
                # Thread run yang selesai setelah shutdown: dibuang (dihitung), bukan crash.
                self.dropped += 1
                return {}
            e = {"seq": self.head + 1, "ts": round(time.time(), 6),
                 "mono": round(time.monotonic(), 6), "type": type_, "run_id": run_id,
                 "playbook_sha256": sha, **data}
            line = (json.dumps(e, ensure_ascii=False, default=str) + "\n").encode("utf-8")
            os.write(self._fd, line)
            if self.fsync:
                os.fsync(self._fd)
            self.head = e["seq"]
            self.ring.append(e)
            self.cond.notify_all()
            return e

    def since(self, since: int, wait: float, limit: int) -> dict:
        deadline = time.monotonic() + wait
        with self.cond:
            if since > self.head:
                return {"events": [], "next": self.head, "head": self.head,
                        "cursor_ahead": True, "truncated": False}
            while self.head <= since and not self.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            oldest = self.ring[0]["seq"] if self.ring else self.head + 1
            out = [e for e in self.ring if e["seq"] > since][:limit]
            return {"events": out, "next": out[-1]["seq"] if out else since,
                    "head": self.head, "oldest": oldest,
                    "truncated": since < oldest - 1 and self.head > since}

    def close(self) -> None:
        with self.cond:
            if not self.closed:
                self.closed = True
                os.close(self._fd)
            self.cond.notify_all()


# --------------------------------------------------------------------------
# Pabrik adapter: spesifikasi klien -> (adapter, target, spesifikasi publik)

def _keys(spec: Mapping, allowed: set[str]) -> None:
    extra = set(spec) - allowed - {"type"}
    if extra:
        raise ValueError(f"kunci adapter tidak dikenal: {sorted(extra)}")


def _num(spec: Mapping, key: str, default: float, lo: float, hi: float) -> float:
    v = spec.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo < v <= hi:
        raise ValueError(f"{key} wajib angka di ({lo}, {hi}]")
    return float(v)


def sim_factory(spec: Mapping, d: "Daemon"):
    _keys(spec, {"scenario", "target", "loading_s", "initial"})
    scen = spec.get("scenario", "happy")
    if scen not in SIM_SCENARIOS:
        raise ValueError(f"scenario wajib salah satu {list(SIM_SCENARIOS)}")
    target = spec.get("target", "sim:default")
    if not (isinstance(target, str) and target.startswith("sim:") and _NAME_RE.match(target)):
        raise ValueError("target sim wajib 'sim:<nama>' ([A-Za-z0-9_.:-])")
    initial = spec.get("initial", "home")
    if not (isinstance(initial, str) and _NAME_RE.match(initial)):
        raise ValueError("initial tidak valid")
    transitions, auto = dict(demo.TRANSITIONS), dict(demo.AUTO)
    if "loading_s" in spec:
        auto["loading"] = ("job_form", _num(spec, "loading_s", 0.3, 0, 60))
    if scen == "sensitive":
        transitions[("job_form", "submit")] = ("session_expired", 0.05)
    if scen == "noop":
        transitions.pop(("home", "open_job"))
    clock = RealClock()
    sim = SimulatedAdapter(initial, clock=clock, transitions=transitions, auto=auto,
                           capabilities=demo.ACTIONS)
    if scen == "popup":
        sim.inject("popup_notice", at=clock.now() + 0.15)
    elif scen == "unknown":
        sim.inject("popup_promo_baru", at=clock.now() + 0.15)
    return sim, target, dict(spec)


def http_factory(spec: Mapping, d: "Daemon"):
    _keys(spec, {"base_url", "actions", "timeout_s"})
    preset = HTTP_ACTION_PRESETS.get(spec.get("actions", "fixture_job"))
    if preset is None:
        raise ValueError(f"actions wajib salah satu preset {sorted(HTTP_ACTION_PRESETS)}")
    url = spec.get("base_url")
    if not isinstance(url, str):
        raise ValueError("base_url wajib string")
    a = HttpJsonAdapter(url, preset, timeout_s=_num(spec, "timeout_s", 0.5, 0, 10))
    return a, f"http:{a.host}:{a.port}", dict(spec)


def cli_factory(spec: Mapping, d: "Daemon"):
    _keys(spec, {"profile", "state_file", "timeout_s"})
    if spec.get("profile", "fixture_job") != "fixture_job":
        raise ValueError("profile wajib 'fixture_job'")
    sf = spec.get("state_file")
    if not isinstance(sf, str) or not sf:
        raise ValueError("state_file wajib string")
    p = (d.cli_root / sf).resolve()
    if not p.is_relative_to(d.cli_root) or not p.is_file():
        raise ValueError("state_file wajib file yang ada di dalam cli-root")
    status_argv, action_argv = fixture_cli.fixture_commands(p)
    a = CliJsonAdapter(status_argv, action_argv, timeout_s=_num(spec, "timeout_s", 0.8, 0, 10))
    return a, f"cli:fixture_job:{p}", {**spec, "state_file": str(p)}


def browser_factory(spec: Mapping, d: "Daemon"):
    _keys(spec, {"profile", "base_url", "timeout_s"})
    prof = BROWSER_PROFILES.get(spec.get("profile")) if isinstance(spec.get("profile"), str) \
        else None
    if prof is None:
        raise ValueError(f"profile wajib salah satu {sorted(BROWSER_PROFILES)}")
    url = spec.get("base_url")
    if not isinstance(url, str) or len(url) > 300:
        raise ValueError("base_url wajib string")
    p = urlsplit(url)
    if p.scheme != "http" or p.username is not None or p.password is not None \
            or p.query or p.fragment or "@" in p.netloc:
        raise ValueError("base_url wajib http:// tanpa kredensial/query/fragment")
    try:
        port = p.port
    except ValueError:
        port = None
    if p.hostname not in ("127.0.0.1", "::1") or port is None:
        raise ValueError("base_url wajib IP loopback literal (127.0.0.1/::1) dengan port eksplisit")
    if not prof["path_re"].match(p.path or "/"):
        raise ValueError("path base_url tidak sesuai profil")
    a = BrowserAdapter(url, state_rules=prof["state_rules"], actions=prof["actions"],
                       timeout_s=_num(spec, "timeout_s", 1.0, 0, 1.5), autostart=False)
    return a, f"browser:{spec['profile']}:{p.hostname}:{port}", dict(spec)


DEFAULT_FACTORIES: dict[str, Callable] = {"sim": sim_factory, "http": http_factory,
                                          "cli": cli_factory, "browser": browser_factory}


# --------------------------------------------------------------------------
# Daemon

@dataclass
class _Lease:
    target: str
    fd: int
    holder: str


@dataclass
class _Active:
    stop: threading.Event
    thread: threading.Thread
    adapter: Any
    target: str


def _now_ts() -> float:
    return round(time.time(), 6)


def _transitions(res: RunResult) -> list[dict]:
    return [{"from": t.from_state, "to": t.to_state, "kind": t.kind, "actions": list(t.actions),
             "attempt": t.attempt, "via": list(t.via), "at_s": round(t.at_s, 4)}
            for t in res.transitions]


def _ensure_private_dir(p: Path) -> None:
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = p.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise RuntimeError(f"direktori {p} wajib milik uid {os.getuid()} dan tidak bisa "
                           "ditulis grup/lainnya")


class Daemon:
    def __init__(self, *, socket_path: str | os.PathLike, state_dir: str | os.PathLike,
                 playbook_root: str | os.PathLike = PROJECT / "playbooks",
                 cli_root: str | os.PathLike | None = None,
                 lease_dir: str | os.PathLike | None = None, ring_size: int = RING_SIZE,
                 fsync: bool = False,
                 adapter_factories: Mapping[str, Callable] | None = None):
        self.socket_path = Path(socket_path).absolute()
        self.state_dir = Path(state_dir).absolute()
        self.playbook_root = Path(playbook_root).resolve()
        _ensure_private_dir(self.state_dir)
        self.cli_root = Path(cli_root or self.state_dir / "cli").resolve()
        self.lease_dir = Path(lease_dir or self.state_dir / "leases").resolve()
        for p in (self.cli_root, self.lease_dir):
            p.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.factories = {**DEFAULT_FACTORIES, **(adapter_factories or {})}
        self._lock = threading.RLock()
        self._leases: dict[str, _Lease] = {}
        self._active: dict[str, _Active] = {}
        self.runs: dict[str, dict] = {}
        self.escalations: dict[str, dict] = {}
        self._server: _Server | None = None
        self._serve_thread: threading.Thread | None = None
        self._stopping = False
        self.started_mono = time.monotonic()
        self._dir_lock_fd = os.open(self.state_dir / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._dir_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._dir_lock_fd)
            raise RuntimeError(f"daemon lain sedang memakai state dir {self.state_dir}") from None
        self.log = EventLog(self.state_dir / "events.jsonl", ring_size, fsync)
        # Sisa profil Chromium dari daemon yang mati mendadak (prosesnya sendiri sudah
        # keluar saat pipa DevTools tertutup); hanya yang pemiliknya terbukti mati.
        self.swept_profiles = sweep_stale_profiles()
        self.recovered = self._recover()

    # ---------------- pemulihan setelah restart

    def _apply(self, e: dict) -> None:
        t = e.get("type")
        if isinstance(e.get("run"), dict) and "run_id" in e["run"]:
            self.runs[e["run"]["run_id"]] = e["run"]
        if isinstance(e.get("escalation"), dict) and "id" in e["escalation"]:
            self.escalations[e["escalation"]["id"]] = e["escalation"]
        if t == "kernel" and e.get("run_id") in self.runs:
            k = e.get("kernel") or {}
            if k.get("ev") == "observasi":
                self.runs[e["run_id"]]["state"] = k.get("state")

    def _recover(self) -> dict:
        for e in self.log.loaded:
            self._apply(e)
        self.log.loaded = []
        aborted, lost = [], []
        with self._lock:
            if self.log.skipped_lines:
                self.log.append("log_corrupt_lines", count=self.log.skipped_lines)
            for run in list(self.runs.values()):
                if run.get("status") != "running":
                    continue
                run.update(status="aborted", code="daemon_restart", finished_ts=_now_ts(),
                           reason="daemon berhenti saat run berjalan; run TIDAK dilanjutkan "
                                  "otomatis")
                self.log.append("run_aborted", run["run_id"], run["playbook"]["sha256"], run=run)
                self._open_escalation(run, code="daemon_restart", reason=run["reason"],
                                      res=None, take_lease=False)
                aborted.append(run["run_id"])
            for esc in self.escalations.values():
                if esc["status"] == "open":
                    try:
                        self._acquire(esc["target"], f"esc:{esc['id']}")
                    except RequestError as err:
                        lost.append(esc["id"])
                        self.log.append("lease_conflict", esc["run_id"], None,
                                        escalation_id=esc["id"], target=esc["target"],
                                        reason=err.msg)
            if self.swept_profiles:
                self.log.append("browser_profiles_swept", count=len(self.swept_profiles),
                                paths=self.swept_profiles[:20])
            self.log.append("daemon_started", pid=os.getpid(), version=VERSION,
                            aborted_runs=aborted, lease_conflicts=lost,
                            open_escalations=sum(1 for e in self.escalations.values()
                                                 if e["status"] == "open"))
        return {"aborted_runs": aborted, "lease_conflicts": lost}

    # ---------------- lease

    def _lease_path(self, target: str) -> Path:
        return self.lease_dir / (hashlib.sha256(target.encode()).hexdigest()[:32] + ".lock")

    def _acquire(self, target: str, holder: str) -> None:
        with self._lock:
            cur = self._leases.get(target)
            if cur is not None:
                raise RequestError(409, f"target {target!r} sedang dipegang {cur.holder}")
            fd = os.open(self._lease_path(target), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise RequestError(409, f"target {target!r} sedang dipegang proses lain "
                                        "(flock)") from None
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps({"target": target, "holder": holder,
                                     "pid": os.getpid()}).encode())
            self._leases[target] = _Lease(target, fd, holder)

    def _release(self, target: str) -> None:
        with self._lock:
            lease = self._leases.pop(target, None)
            if lease is not None:
                os.close(lease.fd)  # menutup fd melepas flock

    # ---------------- API (dipanggil handler HTTP; juga bisa dipanggil langsung)

    def status(self) -> dict:
        with self._lock:
            return {"ok": True, "version": VERSION, "pid": os.getpid(),
                    "uptime_s": round(time.monotonic() - self.started_mono, 3),
                    "socket": str(self.socket_path), "state_dir": str(self.state_dir),
                    "log": str(self.log.path), "head_seq": self.log.head,
                    "active_runs": sorted(self._active),
                    "leases": {t: l.holder for t, l in sorted(self._leases.items())},
                    "open_escalations": sum(1 for e in self.escalations.values()
                                            if e["status"] == "open"),
                    "recovered": self.recovered}

    def events(self, since: int, wait: float, limit: int) -> dict:
        return {"ok": True, **self.log.since(since, min(max(wait, 0.0), MAX_WAIT_S),
                                             max(1, min(limit, 1000)))}

    def start_run(self, body: Any) -> dict:
        if not isinstance(body, dict):
            raise RequestError(400, "body wajib objek JSON")
        extra = set(body) - {"playbook", "adapter"}
        if extra:
            raise RequestError(400, f"kunci tidak dikenal: {sorted(extra)}")
        with self._lock:
            if self._stopping:
                raise RequestError(503, "daemon sedang berhenti")
        rel = body.get("playbook")
        if not isinstance(rel, str) or not rel or "\0" in rel:
            raise RequestError(400, "playbook wajib path string")
        p = (self.playbook_root / rel).resolve()
        if not p.is_relative_to(self.playbook_root) or p.suffix != ".json" or not p.is_file():
            raise RequestError(400, "playbook wajib file .json yang ada di dalam playbook-root")
        raw = p.read_bytes()
        if len(raw) > 1024 * 1024:
            raise RequestError(400, "playbook > 1 MiB")
        sha = hashlib.sha256(raw).hexdigest()
        try:
            obj = loads_strict(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise RequestError(400, f"JSON playbook tidak valid: {e}") from None
        spec = body.get("adapter")
        if not isinstance(spec, dict) or spec.get("type") not in self.factories:
            raise RequestError(400, f"adapter.type wajib salah satu {sorted(self.factories)}")
        try:
            adapter, target, public = self.factories[spec["type"]](spec, self)
        except (ValueError, TypeError) as e:
            raise RequestError(400, f"adapter tidak valid: {e}") from None
        run_id = "run-" + uuid.uuid4().hex[:12]
        try:
            pb = parse_playbook(obj, adapter.capabilities())
            ex = Executor(adapter, pb, clock=RealClock(),
                          on_event=lambda e: self._on_kernel(run_id, sha, e))
            self._acquire(target, f"run:{run_id}")
        except PlaybookError as e:
            _close(adapter)
            raise RequestError(400, str(e)) from None
        except BaseException:
            _close(adapter)
            raise
        stop = threading.Event()
        record = {"run_id": run_id, "status": "running", "code": None, "reason": None,
                  "target": target, "adapter": public,
                  "playbook": {"path": str(p.relative_to(self.playbook_root)), "name": pb.name,
                               "version": pb.version, "sha256": sha},
                  "started_ts": _now_ts(), "finished_ts": None, "state": None,
                  "escalation_id": None}
        th = threading.Thread(target=self._run_thread, args=(run_id, ex, stop, adapter, target, sha),
                              daemon=True, name=f"run-{run_id}")
        with self._lock:
            self.runs[run_id] = record
            self._active[run_id] = _Active(stop, th, adapter, target)
            self.log.append("run_started", run_id, sha, run=dict(record))
        th.start()
        return {"ok": True, "run": dict(record)}

    def stop_run(self, run_id: str) -> dict:
        with self._lock:
            if run_id not in self.runs:
                raise RequestError(404, f"run {run_id!r} tidak dikenal")
            act = self._active.get(run_id)
            if act is None:
                raise RequestError(409, f"run {run_id!r} tidak sedang berjalan "
                                        f"(status {self.runs[run_id]['status']})")
            act.stop.set()
            self.log.append("run_stop_requested", run_id, self.runs[run_id]["playbook"]["sha256"])
        return {"ok": True, "run_id": run_id}

    def get_run(self, run_id: str) -> dict:
        with self._lock:
            if run_id not in self.runs:
                raise RequestError(404, f"run {run_id!r} tidak dikenal")
            return {"ok": True, "run": json.loads(json.dumps(self.runs[run_id]))}

    def list_runs(self, limit: int) -> dict:
        keys = ("run_id", "status", "code", "target", "started_ts", "finished_ts")
        with self._lock:
            runs = sorted(self.runs.values(), key=lambda r: r["started_ts"], reverse=True)
            return {"ok": True, "runs": [{k: r.get(k) for k in keys} | {"playbook": r["playbook"]["name"]}
                                         for r in runs[:max(1, min(limit, 500))]]}

    def list_escalations(self, include_all: bool) -> dict:
        with self._lock:
            out = [e for e in self.escalations.values() if include_all or e["status"] == "open"]
            out.sort(key=lambda e: e["opened_ts"])
            return {"ok": True, "escalations": json.loads(json.dumps(out))}

    @staticmethod
    def _attention_priority(esc: dict) -> int:
        # Angka kecil = lebih dulu dibangunkan ke supervisor. Sensitif dan
        # efek-tidak-diketahui tidak pernah kalah oleh unknown biasa.
        code = str(esc.get("code") or "")
        if code in ("sensitive", "wedged", "daemon_restart", "daemon_error"):
            return 0
        if code in ("deadline", "adapter_start_failed", "act_failed", "act_error"):
            return 1
        return 2

    def _attention_snapshot(self) -> dict:
        now = _now_ts()
        with self._lock:
            open_esc = [dict(e) for e in self.escalations.values() if e["status"] == "open"]
            active = sorted(self._active)
            leases = {t: l.holder for t, l in sorted(self._leases.items())}
            head = self.log.head
        items = []
        for e in open_esc:
            item = json.loads(json.dumps(e))
            item["priority"] = self._attention_priority(e)
            item["age_s"] = round(max(0.0, now - float(e.get("opened_ts") or now)), 3)
            items.append(item)
        items.sort(key=lambda e: (e["priority"], e["opened_ts"]))
        return {"ok": True, "head_seq": head, "attention": items,
                "summary": {"active_runs": active, "active_count": len(active),
                            "open_escalations": len(items),
                            "oldest_escalation_age_s": max((i["age_s"] for i in items),
                                                           default=0.0),
                            "leases": leases}}

    def attention(self, wait: float = 0.0) -> dict:
        """Kanal sempit supervisor: keadaan yang butuh keputusan SEKARANG.

        Level-triggered, bukan aliran event: supervisor yang terlambat tetap
        melihat daftar yang benar. Long-poll hanya menunggu sampai ada
        eskalasi terbuka atau wait habis; event kernel biasa tidak membangunkan
        supervisor sebagai keputusan.
        """
        wait = min(max(wait, 0.0), MAX_WAIT_S)
        deadline = time.monotonic() + wait
        while True:
            snap = self._attention_snapshot()
            remaining = deadline - time.monotonic()
            if snap["attention"] or remaining <= 0:
                return snap
            # Tunggu event apa pun lewat long-poll log, lalu nilai ulang keadaan.
            self.log.since(snap["head_seq"], remaining, 1)

    def resolve(self, esc_id: str, body: Any) -> dict:
        if not isinstance(body, dict) or not isinstance(body.get("abort"), bool):
            raise RequestError(400, "body wajib {\"abort\": true|false, \"note\"?: str}")
        if set(body) - {"abort", "note"}:
            raise RequestError(400, f"kunci tidak dikenal: {sorted(set(body) - {'abort', 'note'})}")
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 500:
            raise RequestError(400, "note wajib string <= 500 karakter")
        with self._lock:
            esc = self.escalations.get(esc_id)
            if esc is None:
                raise RequestError(404, f"eskalasi {esc_id!r} tidak dikenal")
            if esc["status"] != "open":
                raise RequestError(409, f"eskalasi {esc_id!r} sudah di-resolve")
            esc["status"] = "resolved"
            esc["resolution"] = {"abort": body["abort"], "note": note, "ts": _now_ts()}
            run = self.runs.get(esc["run_id"])
            if run is not None:
                run["resolution"] = "aborted" if body["abort"] else "handled"
                if body["abort"]:
                    run["status"] = "aborted"
            lease = self._leases.get(esc["target"])
            if lease is not None and lease.holder == f"esc:{esc_id}":
                self._release(esc["target"])
            self.log.append("escalation_resolved", esc["run_id"],
                            esc["playbook"].get("sha256"), escalation=dict(esc),
                            **({"run": dict(run)} if run is not None else {}))
            return {"ok": True, "escalation": json.loads(json.dumps(esc))}

    # ---------------- run

    def _on_kernel(self, run_id: str, sha: str, e: dict) -> None:
        # L1: append log (I/O, fsync opsional) di LUAR lock daemon agar satu
        # run yang lambat menulis tidak menahan status/stop/resolve run lain.
        # EventLog punya lock/cond sendiri untuk seq dan long-poll.
        if e.get("ev") == "observasi":
            with self._lock:
                if run_id in self.runs:
                    self.runs[run_id]["state"] = e.get("state")
        self.log.append("kernel", run_id, sha, kernel=e)

    def _run_thread(self, run_id: str, ex: Executor, stop: threading.Event, adapter: Any,
                    target: str, sha: str) -> None:
        res: RunResult | None = None
        try:
            start = getattr(adapter, "start", None)
            if callable(start):   # adapter berat (browser) dijalankan setelah lease didapat
                t0 = time.monotonic()
                try:
                    start()
                except BrowserStartError as e:
                    self.log.append("adapter_start_failed", run_id, sha, reason=str(e)[:300])
                    raise
                self.log.append("adapter_started", run_id, sha,
                                elapsed_s=round(time.monotonic() - t0, 3))
            res = ex.run(stop)
            outcome = {"status": res.status, "code": res.code, "reason": res.reason}
        except BrowserStartError as e:
            outcome = {"status": "escalate", "code": "adapter_start_failed",
                       "reason": str(e)[:300]}
        except BaseException as e:  # noqa: BLE001 - tidak boleh hilang diam-diam
            outcome = {"status": "error", "code": "daemon_error",
                       "reason": f"{type(e).__name__}: {str(e)[:200]}"}
        finally:
            _close(adapter)
        with self._lock:
            run = self.runs[run_id]
            run.update(outcome, finished_ts=_now_ts())
            if res is not None:
                run.update(state=res.state, rule_state=res.rule_state,
                           last_action=res.last_action, last_action_ok=res.last_action_ok,
                           steps=res.steps, observations=res.observations,
                           elapsed_s=round(res.elapsed_s, 4), transitions=_transitions(res))
            self._active.pop(run_id, None)
            self.log.append("run_finished", run_id, sha, run=dict(run))
            if outcome["status"] in ("escalate", "error"):
                self._open_escalation(run, code=outcome["code"], reason=outcome["reason"],
                                      res=res, take_lease=True)
            else:
                self._release(target)

    def _open_escalation(self, run: dict, *, code: str, reason: str, res: RunResult | None,
                         take_lease: bool) -> dict:
        esc_id = "esc-" + uuid.uuid4().hex[:12]
        obs = res.last_observation if res is not None else None
        last_obs = None
        if obs is not None:
            last_obs = {"state": obs.state, "confidence": obs.confidence, "seq": obs.seq,
                        "age_s": round(time.monotonic() - obs.captured_at, 4),
                        "facts": sanitize_facts(dict(obs.facts)), "detail": obs.detail}
        esc = {"id": esc_id, "status": "open", "run_id": run["run_id"], "target": run["target"],
               "code": code, "reason": reason, "playbook": dict(run["playbook"]),
               "state": run.get("state"), "rule_state": run.get("rule_state"),
               "last_action": run.get("last_action"),
               "last_action_ok": run.get("last_action_ok"),
               "available_actions": list(res.available_actions) if res is not None else [],
               "last_observation": last_obs,
               "transitions": (run.get("transitions") or [])[-10:],
               "opened_ts": _now_ts(), "resolution": None}
        self.escalations[esc_id] = esc
        run["escalation_id"] = esc_id
        if take_lease:
            lease = self._leases.get(run["target"])
            if lease is not None:
                lease.holder = f"esc:{esc_id}"   # target tetap ditahan, tanpa jendela lepas
        self.log.append("escalation_opened", run["run_id"], run["playbook"]["sha256"],
                        escalation=dict(esc))
        return esc

    # ---------------- server

    def start(self) -> "Daemon":
        """Bind socket lalu layani di thread latar. Kembali setelah siap."""
        self._server = _Server.create(self.socket_path, self)
        self._serve_thread = threading.Thread(target=self._server.serve_forever,
                                              kwargs={"poll_interval": 0.1}, daemon=True,
                                              name="daemon-http")
        self._serve_thread.start()
        return self

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            if self._stopping:
                return
            self._stopping = True
            active = list(self._active.values())
            for a in active:
                a.stop.set()
        deadline = time.monotonic() + timeout
        for a in active:
            a.thread.join(max(0.0, deadline - time.monotonic()))
        for a in active:
            if a.thread.is_alive():
                # Thread run belum selesai (mis. Chromium masih start): tutup adapternya
                # dari sini agar tidak ada proses browser yang hidup lebih lama dari daemon.
                # close() BrowserAdapter aman dari thread lain dan membatalkan start().
                _close(a.adapter)
                a.thread.join(2.0)
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server.unlink_socket()
        with self._lock:
            self.log.append("daemon_stopped", pid=os.getpid(),
                            still_active=sorted(self._active))
            for t in list(self._leases):
                self._release(t)
        self.log.close()
        os.close(self._dir_lock_fd)


def _close(adapter: Any) -> None:
    close = getattr(adapter, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# HTTP di atas Unix socket

class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False

    @classmethod
    def create(cls, path: Path, daemon: Daemon) -> "_Server":
        _ensure_private_dir(path.parent)
        if os.path.lexists(path):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise RuntimeError(f"{path} ada dan bukan socket; tidak ditimpa")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(path))
                raise RuntimeError(f"daemon lain sudah melayani {path}")
            except (ConnectionRefusedError, FileNotFoundError):
                os.unlink(path)  # socket basi dari proses yang mati
            finally:
                probe.close()
        srv = cls(str(path), _Handler, bind_and_activate=False)
        srv.daemon = daemon
        try:
            srv.server_bind()
            os.chmod(path, 0o600)   # sebelum listen(): belum ada yang bisa connect
            srv.server_activate()
        except BaseException:
            srv.server_close()
            raise
        srv.inode = os.stat(path).st_ino
        return srv

    def unlink_socket(self) -> None:
        try:
            if os.stat(self.server_address).st_ino == self.inode:
                os.unlink(self.server_address)
        except FileNotFoundError:
            pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "live-executor-daemon/3"

    def log_message(self, fmt: str, *args: Any) -> None:  # senyap; log ada di events.jsonl
        pass

    @property
    def d(self) -> Daemon:
        return self.server.daemon  # type: ignore[attr-defined]

    def _send(self, status: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _peer_ok(self) -> bool:
        try:
            raw = self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                             struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
        except OSError:
            return False
        return uid == os.getuid()

    def _body(self) -> Any:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise RequestError(400, "Content-Length tidak valid") from None
        if n > MAX_BODY:
            raise RequestError(413, f"body > {MAX_BODY} byte")
        if n <= 0:
            return {}
        try:
            return loads_strict(self.rfile.read(n).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise RequestError(400, f"JSON tidak valid: {e}") from None

    def _dispatch(self, method: str) -> None:
        try:
            if not self._peer_ok():
                raise RequestError(403, "peer uid berbeda")
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            parts = [x for x in u.path.split("/") if x]
            self._send(200, self._route(method, parts, q))
        except RequestError as e:
            self._send(e.status, {"ok": False, "error": e.msg})
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            self._send(500, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"})

    def _route(self, method: str, parts: list[str], q: dict) -> dict:
        d = self.d

        def qnum(key: str, default: float, typ: type) -> Any:
            if key not in q:
                return default
            try:
                return typ(q[key][-1])
            except ValueError:
                raise RequestError(400, f"parameter {key} tidak valid") from None

        def rid(x: str) -> str:
            if not _ID_RE.match(x):
                raise RequestError(404, "id tidak valid")
            return x

        if method == "GET":
            if parts == ["status"]:
                return d.status()
            if parts == ["events"]:
                return d.events(qnum("since", 0, int), qnum("wait", 0.0, float),
                                qnum("limit", 500, int))
            if parts == ["runs"]:
                return d.list_runs(qnum("limit", 50, int))
            if len(parts) == 2 and parts[0] == "runs":
                return d.get_run(rid(parts[1]))
            if parts == ["escalations"]:
                return d.list_escalations(q.get("all", ["0"])[-1] in ("1", "true"))
            if parts == ["attention"]:
                return d.attention(qnum("wait", 0.0, float))
        elif method == "POST":
            body = self._body()
            if parts == ["runs"]:
                return d.start_run(body)
            if len(parts) == 3 and parts[0] == "runs" and parts[2] == "stop":
                return d.stop_run(rid(parts[1]))
            if len(parts) == 3 and parts[0] == "escalations" and parts[2] == "resolve":
                return d.resolve(rid(parts[1]), body)
        raise RequestError(404, f"tidak ada endpoint {method} /{'/'.join(parts)}")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Daemon perantara live (Unix socket)")
    ap.add_argument("--socket", default=default_socket_path())
    ap.add_argument("--state-dir", default=default_state_dir())
    ap.add_argument("--playbook-root", default=str(PROJECT / "playbooks"))
    ap.add_argument("--cli-root", default=None)
    ap.add_argument("--lease-dir", default=None)
    ap.add_argument("--fsync", action="store_true", help="fsync setiap event (lebih lambat)")
    args = ap.parse_args(argv)
    try:
        d = Daemon(socket_path=args.socket, state_dir=args.state_dir,
                   playbook_root=args.playbook_root, cli_root=args.cli_root,
                   lease_dir=args.lease_dir, fsync=args.fsync)
        d.start()
    except RuntimeError as e:
        print(f"GAGAL {e}", file=sys.stderr, flush=True)
        return 1
    done = threading.Event()

    def _stop(*_: Any) -> None:
        done.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"READY {d.socket_path}", flush=True)
    while not done.wait(0.5):
        pass
    d.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
