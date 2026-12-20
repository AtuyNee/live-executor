"""Server HTTP fixture lokal (stdlib saja) untuk menguji HttpJsonAdapter.

Bukan aplikasi nyata: state machine "job/wizard" generik yang bisa
disuntik fault secara deterministik. Hanya bind ke loopback.

Jalankan:  python3 fixture_server.py --port 0
           -> mencetak satu baris "PORT <n>" ke stdout lalu melayani.

Endpoint
- GET  /state    -> {"state", "confidence", "seq", "age_s", "facts"}
                    seq naik setiap state yang dilaporkan berubah (versi state).
                    age_s = umur snapshot saat respons dikirim (jujur).
- POST /actions  <- {"kind", "target", "args", "if_state"?, "request_id"?}
                    -> 200 {"ok": true, "state", "seq"} bila diterapkan
                       (aksi diterapkan SEBELUM respons dikirim; seq = versi
                       state setelah aksi), 409 {"ok": false, "error"} bila
                       prasyarat if_state gagal / aksi tidak berlaku, 400 bila cacat.
- POST /_control <- {"faults": {...}, "clear_faults": true, "inject": "popup_notice",
                     "reset": {"state": "home"}}   (khusus harness test)
- GET  /_log     -> {"actions": [...], "state", "seq", "faults"}
- GET  /health

State machine (state dasar + overlay):
    home --click open_job--> loading --(loading_s)--> wizard_details
    wizard_details --fill details_form--> wizard_confirm
    wizard_confirm --click submit--> submitting --(submitting_s)--> done
    overlay popup_notice (ditutup click popup_close) / login_required (sensitif,
    tidak bisa ditutup). Timer state dasar tetap berjalan di bawah overlay.

Fault
- Per-request (query ?key=v, header X-Fault-Key-Name: v, atau persisten lewat
  env FIXTURE_FAULTS / /_control dengan "scope": all|state|actions dan
  "count": N kali lalu hilang):
    latency_ms, status (mis. 500), hang (+hang_s), stale_s (snapshot lama
    dengan age_s jujur), bad_json, drop (tutup koneksi tanpa respons),
    confidence (laporkan keyakinan lebih rendah), leak_secret (facts berisi
    kunci mirip secret palsu, untuk menguji penyaringan adapter).
- Persisten saja (env/_control): popup_on_enter=<state> (sekali),
  login_on_enter=<state>, loading_s, submitting_s, ignore_actions.
Env FIXTURE_FAULTS berisi objek JSON; FIXTURE_INITIAL = state awal.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

# Binding aksi kernel -> payload HTTP yang dipahami fixture ini. Dipakai
# sebagai konfigurasi HttpJsonAdapter untuk lingkungan fixture.
JOB_ACTIONS: dict[str, dict[str, Any]] = {
    "open_job": {"kind": "click", "target": "open_job"},
    "fill_details": {"kind": "fill", "target": "details_form", "args": {"title": "uji"}},
    "submit": {"kind": "click", "target": "submit"},
    "dismiss_popup": {"kind": "click", "target": "popup_close"},
}

BASE_STATES = ("home", "loading", "wizard_details", "wizard_confirm", "submitting", "done")
OVERLAYS = ("popup_notice", "login_required")
TRANSITIONS = {
    ("home", "click", "open_job"): "loading",
    ("wizard_details", "fill", "details_form"): "wizard_confirm",
    ("wizard_confirm", "click", "submit"): "submitting",
}
DISMISS = {("popup_notice", "click", "popup_close")}
AUTO = {"loading": ("wizard_details", "loading_s"), "submitting": ("done", "submitting_s")}
DEFAULT_TIMING = {"loading_s": 0.1, "submitting_s": 0.1}

REQUEST_FAULTS: dict[str, type] = {
    "latency_ms": float, "status": int, "hang": bool, "hang_s": float, "stale_s": float,
    "bad_json": bool, "drop": bool, "confidence": float, "leak_secret": bool,
}
STATE_FAULTS: dict[str, type] = {
    "popup_on_enter": str, "login_on_enter": str, "loading_s": float,
    "submitting_s": float, "ignore_actions": bool, "scope": str, "count": int,
}
MAX_BODY = 16 * 1024
HISTORY_MAX = 2000


def _conv(typ: type, v: Any) -> Any:
    if typ is bool:
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on")
    if typ is str:
        if not isinstance(v, str):
            raise ValueError("wajib string")
        return v
    if isinstance(v, bool):
        raise ValueError("bool bukan angka")
    return typ(v)


def parse_faults(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("faults wajib objek")
    out: dict[str, Any] = {}
    for k, v in raw.items():
        typ = REQUEST_FAULTS.get(k) or STATE_FAULTS.get(k)
        if typ is None:
            raise ValueError(f"fault tidak dikenal: {k!r}")
        out[k] = _conv(typ, v)
    if out.get("scope", "all") not in ("all", "state", "actions"):
        raise ValueError("scope wajib all|state|actions")
    return out


class World:
    """State machine fixture. Semua akses lewat lock; waktu = time.monotonic()."""

    def __init__(self, initial: str = "home", faults: dict | None = None):
        if initial not in BASE_STATES:
            raise ValueError(f"state awal tidak dikenal: {initial!r}")
        self.lock = threading.Lock()
        self.faults: dict[str, Any] = dict(faults or {})
        self.actions: list[dict] = []
        self._reset(initial, time.monotonic())

    # -- internal (lock sudah dipegang)

    def _reset(self, initial: str, now: float) -> None:
        self.base, self.base_since, self.overlay, self.seq = initial, now, None, 0
        self.history: list[tuple[float, int, str]] = [(now, 0, initial)]

    @property
    def reported(self) -> str:
        return self.overlay or self.base

    def _record(self, t: float) -> None:
        if self.reported != self.history[-1][2]:
            self.seq += 1
            self.history.append((t, self.seq, self.reported))
            del self.history[:-HISTORY_MAX]

    def _enter_base(self, new: str, t: float) -> None:
        self.base, self.base_since = new, t
        if self.faults.get("login_on_enter") == new:
            self.overlay = "login_required"
        elif self.faults.get("popup_on_enter") == new and self.overlay is None:
            self.overlay = "popup_notice"
            self.faults.pop("popup_on_enter")  # sekali saja
        self._record(t)

    def _advance(self, now: float) -> None:
        while self.base in AUTO:
            nxt, key = AUTO[self.base]
            due = self.base_since + float(self.faults.get(key, DEFAULT_TIMING[key]))
            if due > now:
                return
            self._enter_base(nxt, due)

    # -- API

    def snapshot(self, now: float, stale_s: float = 0.0) -> tuple[str, int, float]:
        """(state, seq, captured_t). stale_s > 0 -> state pada (now - stale_s)."""
        with self.lock:
            self._advance(now)
            if stale_s <= 0:
                return self.reported, self.seq, now
            t = now - stale_s
            state, seq = self.history[0][2], self.history[0][1]
            for ht, hs, hst in self.history:
                if ht <= t:
                    state, seq = hst, hs
                else:
                    break
            return state, seq, t

    def act(self, now: float, body: dict) -> tuple[int, dict]:
        with self.lock:
            self._advance(now)
            kind, target, if_state = body.get("kind"), body.get("target"), body.get("if_state")
            cur = self.reported
            entry = {"t": now, "kind": kind, "target": target, "if_state": if_state,
                     "request_id": body.get("request_id"), "state_before": cur,
                     "applied": False}
            self.actions.append(entry)
            if if_state is not None and if_state != cur:
                entry["result"] = "precondition_failed"
                return 409, {"ok": False, "error": "precondition_failed", "state": cur,
                             "seq": self.seq}
            key = (cur, kind, target)
            if self.faults.get("ignore_actions"):
                pass  # diterima tanpa efek (untuk menguji no_transition)
            elif self.overlay is not None and key in DISMISS:
                self.overlay = None
                self._record(now)
            elif self.overlay is None and key in TRANSITIONS:
                self._enter_base(TRANSITIONS[key], now)
            else:
                entry["result"] = "not_applicable"
                return 409, {"ok": False, "error": "not_applicable", "state": cur,
                             "seq": self.seq}
            entry["applied"], entry["result"] = True, "ok"
            entry["state_after"] = self.reported
            return 200, {"ok": True, "state": self.reported, "seq": self.seq}

    def request_faults(self, endpoint: str) -> dict[str, Any]:
        """Fault per-request persisten yang berlaku untuk endpoint ini."""
        with self.lock:
            pf = self.faults
            if pf.get("scope", "all") not in ("all", endpoint):
                return {}
            active = {k: pf[k] for k in REQUEST_FAULTS if k in pf}
            if active and "count" in pf:
                pf["count"] -= 1
                if pf["count"] <= 0:
                    for k in list(REQUEST_FAULTS) + ["count", "scope"]:
                        pf.pop(k, None)
            return active

    def control(self, body: dict) -> dict:
        now = time.monotonic()
        with self.lock:
            if body.get("clear_faults"):
                self.faults.clear()
            if "faults" in body:
                self.faults.update(parse_faults(body["faults"]))
            if "reset" in body:
                st = (body["reset"] or {}).get("state", "home")
                if st not in BASE_STATES:
                    raise ValueError(f"state reset tidak dikenal: {st!r}")
                self._reset(st, now)
            if "inject" in body:
                ov = body["inject"]
                if ov not in OVERLAYS:
                    raise ValueError(f"overlay tidak dikenal: {ov!r}")
                self._advance(now)
                self.overlay = ov
                self._record(now)
            return {"ok": True, "state": self.reported, "seq": self.seq,
                    "faults": dict(self.faults)}

    def log(self) -> dict:
        with self.lock:
            self._advance(time.monotonic())
            return {"actions": [dict(a) for a in self.actions], "state": self.reported,
                    "seq": self.seq, "faults": dict(self.faults)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"   # satu request per koneksi
    server_version = "live-executor-fixture/1"

    def log_message(self, fmt: str, *args: Any) -> None:  # senyap
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    @property
    def world(self) -> World:
        return self.server.world  # type: ignore[attr-defined]

    def _send_json(self, status: int, obj: Any = None, raw: bytes | None = None) -> None:
        body = raw if raw is not None else json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _faults(self, endpoint: str) -> dict[str, Any]:
        f = self.world.request_faults(endpoint)
        q = parse_qs(urlsplit(self.path).query)
        for k, typ in REQUEST_FAULTS.items():
            if k in q:
                f[k] = _conv(typ, q[k][-1])
            h = self.headers.get("X-Fault-" + k.replace("_", "-"))
            if h is not None:
                f[k] = _conv(typ, h)
        return f

    def _pre_faults(self, f: dict) -> bool:
        """Terapkan hang/latency/drop/status. True = respons sudah ditangani."""
        if f.get("hang"):
            self.server.stop_event.wait(f.get("hang_s", 30.0))  # type: ignore[attr-defined]
        if f.get("latency_ms"):
            time.sleep(f["latency_ms"] / 1000.0)
        if f.get("drop"):
            self.close_connection = True
            return True
        status = f.get("status")
        if status is not None and status != 200:
            self._send_json(status, {"ok": False, "error": "fault_injected", "status": status})
            return True
        return False

    def _read_json(self) -> Any:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            raise ValueError("Content-Length wajib 1..16384")
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            return self._send_json(200, {"ok": True})
        if path == "/_log":
            return self._send_json(200, self.world.log())
        if path != "/state":
            return self._send_json(404, {"ok": False, "error": "not_found"})
        arrival = time.monotonic()
        try:
            f = self._faults("state")
        except ValueError as e:
            return self._send_json(400, {"ok": False, "error": f"fault: {e}"})
        state, seq, captured = self.world.snapshot(arrival, float(f.get("stale_s", 0.0)))
        if self._pre_faults(f):
            return
        if f.get("bad_json"):
            return self._send_json(200, raw=b'{"state": "home", "seq": ')
        facts: dict[str, Any] = {"screen": state}
        if f.get("leak_secret"):
            facts["session_token"] = "palsu-bukan-rahasia-123"
            facts["profile"] = {"password": "palsu", "name": "uji"}
        self._send_json(200, {"state": state, "confidence": float(f.get("confidence", 1.0)),
                              "seq": seq, "age_s": round(time.monotonic() - captured, 6),
                              "facts": facts})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        try:
            body = self._read_json()
        except (ValueError, UnicodeDecodeError) as e:
            return self._send_json(400, {"ok": False, "error": f"body: {e}"})
        if path == "/_control":
            try:
                return self._send_json(200, self.world.control(body))
            except (ValueError, TypeError, AttributeError) as e:
                return self._send_json(400, {"ok": False, "error": str(e)})
        if path != "/actions":
            return self._send_json(404, {"ok": False, "error": "not_found"})
        try:
            f = self._faults("actions")
        except ValueError as e:
            return self._send_json(400, {"ok": False, "error": f"fault: {e}"})
        if self._pre_faults(f):
            return
        if not isinstance(body, dict) or not isinstance(body.get("kind"), str):
            return self._send_json(400, {"ok": False, "error": "kind wajib string"})
        status, payload = self.world.act(time.monotonic(), body)
        self._send_json(status, payload)


def make_server(host: str = "127.0.0.1", port: int = 0, initial: str = "home",
                faults: dict | None = None, verbose: bool = False) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("fixture hanya boleh bind ke loopback")
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    srv.world = World(initial, parse_faults(faults or {}))  # type: ignore[attr-defined]
    srv.stop_event = threading.Event()  # type: ignore[attr-defined]
    srv.verbose = verbose  # type: ignore[attr-defined]
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--initial", default=os.environ.get("FIXTURE_INITIAL", "home"))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    faults = json.loads(os.environ.get("FIXTURE_FAULTS") or "{}")
    srv = make_server(args.host, args.port, args.initial, faults, args.verbose)

    def _stop(*_: Any) -> None:
        srv.stop_event.set()  # type: ignore[attr-defined]
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"PORT {srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever(poll_interval=0.05)
    finally:
        srv.server_close()
    return 0


# --------------------------------------------------------------------------
# Harness subprocess (dipakai test dan benchmark)

class FixtureProcess:
    """Menjalankan fixture sebagai subprocess nyata pada port ephemeral.

    Klien kontrol memakai http.client langsung (bukan urllib) agar tidak
    terpengaruh variabel proxy lingkungan.
    """

    def __init__(self, *, faults: dict | None = None, initial: str = "home",
                 python: str = sys.executable):
        self.faults, self.initial, self.python = faults, initial, python
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self._stderr = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, timeout: float = 5.0) -> "FixtureProcess":
        env = dict(os.environ)
        env.pop("FIXTURE_FAULTS", None)
        if self.faults:
            env["FIXTURE_FAULTS"] = json.dumps(self.faults)
        self._stderr = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [self.python, "-I", str(Path(__file__).resolve()), "--port", "0",
             "--initial", self.initial],
            stdout=subprocess.PIPE, stderr=self._stderr, stdin=subprocess.DEVNULL, env=env)
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        line = self.proc.stdout.readline().decode() if ready else ""
        if not line.startswith("PORT "):
            self._stderr.seek(0)
            err = self._stderr.read()[-2000:].decode(errors="replace")
            self.stop()
            raise RuntimeError(f"fixture gagal start: {line!r}\n{err}")
        self.port = int(line.split()[1])
        return self

    def _request(self, method: str, path: str, body: Any = None) -> dict:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if data else {}
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            out = json.loads(resp.read().decode() or "{}")
            if resp.status != 200:
                raise RuntimeError(f"{method} {path} -> {resp.status}: {out}")
            return out
        finally:
            conn.close()

    def control(self, **body: Any) -> dict:
        return self._request("POST", "/_control", body)

    def log(self) -> dict:
        return self._request("GET", "/_log")

    def kill(self) -> None:
        """Matikan paksa (simulasi server crash)."""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(5)
            if self.proc.stdout:
                self.proc.stdout.close()
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None

    def __enter__(self) -> "FixtureProcess":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def free_port_closed() -> int:
    """Port loopback yang (hampir pasti) tidak ada pendengarnya."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    sys.exit(main())
