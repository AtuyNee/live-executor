"""HttpJsonAdapter: adapter nyata pertama — API HTTP/JSON lokal.

Kontrak wire (server lingkungan):

    GET  <state_path>   -> 200 {"state": str, "confidence"?: [0,1] (default 1.0),
                                "seq"?: int>=0, "age_s"?: >=0 | "captured_at_offset"?: <=0,
                                "facts"?: object, "detail"?: str}
    POST <actions_path> <- {"kind": str, "target": str|null, "args": object,
                            "request_id": str, "if_state"?: str}
                        -> 2xx {"ok": true, "seq"?: int}   (aksi sudah DITERAPKAN)
                           409 = ditolak tanpa efek (prasyarat/aksi tak berlaku)

Jaminan adapter terhadap kontrak kernel:

- Hanya http:// ke loopback (127.0.0.0/8, ::1, localhost) kecuali
  allow_remote=True diberikan eksplisit. Tanpa proxy, tanpa redirect.
- Batas waktu NYATA per request (connect + kirim + seluruh respons), bukan
  per-recv, plus batas ukuran respons 64 KiB. Set timeout_s lebih kecil dari
  observe_timeout_s/act_timeout_s playbook agar kegagalan tampil sebagai
  observasi "unknown"/ActResult ok=False, bukan "wedged" di kernel.
- observe() tidak pernah melempar untuk kegagalan I/O/HTTP/JSON: hasilnya
  Observation(state="unknown", confidence=0, facts={"error": kode, ...}).
  "unknown" tidak pernah menjadi bukti transisi; kernel mengeskalasi (atau
  menoleransi sampai unknown_grace_s). Bug pemrograman tetap melempar dan
  menjadi eskalasi observe_error.
- captured_at: t_terima - umur_dilaporkan_server (age_s, atau -captured_at_offset).
  Tanpa laporan umur, server dianggap mengirim state live (umur 0). Galat
  sisa = waktu transit respons (sub-ms di loopback), ke arah "terlalu segar".
  Bila server mengirim seq di /state DAN di respons aksi, kausalitas
  dikoreksi persis lewat nomor versi: snapshot dengan seq >= seq_aksi diberi
  captured_at >= sent_at (bukti sah), seq < seq_aksi diberi captured_at <
  sent_at (bukan bukti). Syarat: server menerapkan aksi sebelum membalas
  POST dan menaikkan seq setiap state berubah.
- captured_at tidak pernah mundur. Snapshot yang lebih tua dari observasi
  sebelumnya tidak "dipoles" segar: dilaporkan unknown (error=out_of_order),
  kecuali seq server membuktikan snapshot tidak lebih tua.
- seq Observation = penghitung adapter, naik tiap panggilan observe()
  (termasuk yang gagal). seq server ada di facts["http"]["server_seq"]; bila
  mundur (server restart), satu observasi unknown (server_seq_regressed)
  lalu pelacakan diulang dari nilai baru.
- sent_at = saat respons POST diterima, yaitu waktu paling awal yang
  menjamin aksi sudah diterapkan server. Lebih lambat dari "byte pertama
  terkirim", sengaja: aman untuk kausalitas.
- act() menolak aksi di luar allowlist TANPA menyentuh jaringan.
  Kegagalan sesudah request terkirim (timeout, putus) dilaporkan ok=False
  dengan teks "efek tidak diketahui" — aksi mungkin sudah terjadi.
- if_state: secara default body aksi membawa if_state=Action.rule_state;
  server yang mendukungnya menolak aksi (409) bila state sudah berubah sejak
  keputusan diambil (menutup jendela race observe->act di sisi server).
- facts dari server disaring: kunci mirip secret (password, token, cookie,
  session, otp, ...) diganti "<disaring>", ukuran dibatasi.
- close() idempoten, memutus request yang sedang berjalan; sesudahnya
  observe() -> unknown(error=closed), act() -> ok=False.

Batas: satu koneksi per request (tanpa keep-alive), tanpa TLS, tanpa
redirect, tanpa retry transport (retry adalah keputusan playbook).
"""
from __future__ import annotations

import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from kernel import Action, ActResult, Clock, Observation, RealClock
from playbook import UNKNOWN, loads_strict

MAX_RESPONSE_BYTES = 64 * 1024
MAX_FACTS_BYTES = 2048
_DETAIL_MAX = 200
_STATE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SECRET_KEY_RE = re.compile(
    r"(?i)(passw|passwd|token|secret|cookie|authoriz|bearer|session|api[_-]?key|otp|"
    r"credential|private[_-]?key|pin$)")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
REDACTED = "<disaring>"


class _TransportError(Exception):
    def __init__(self, code: str, msg: str, *, sent: bool = False):
        super().__init__(msg)
        self.code, self.msg, self.sent = code, msg, sent


class _TooLarge(Exception):
    pass


class _DeadlineReader(io.RawIOBase):
    """Pembaca socket dengan tenggat TOTAL dan batas ukuran."""

    def __init__(self, sock: socket.socket, deadline: float, limit: int):
        self._sock, self._deadline, self._limit, self._total = sock, deadline, limit, 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("tenggat respons habis")
        self._sock.settimeout(remaining)
        n = self._sock.recv_into(b)
        self._total += n
        if self._total > self._limit:
            raise _TooLarge(f"respons > {self._limit} byte")
        return n


class _SockShim:
    """http.client.HTTPResponse hanya memanggil sock.makefile('rb')."""

    def __init__(self, reader: _DeadlineReader):
        self._reader = reader

    def makefile(self, *_: Any, **__: Any) -> io.BufferedReader:
        return io.BufferedReader(self._reader)


def _short(s: Any) -> str:
    s = str(s)
    return s if len(s) <= _DETAIL_MAX else s[:_DETAIL_MAX] + "…"


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def sanitize_facts(obj: Any, depth: int = 0) -> Any:
    """Saring kunci mirip secret, potong string/list panjang, batasi kedalaman."""
    if depth > 4:
        return "<terlalu dalam>"
    if isinstance(obj, dict):
        out = {}
        for k, v in list(obj.items())[:50]:
            ks = str(k)[:64]
            out[ks] = REDACTED if _SECRET_KEY_RE.search(ks) else sanitize_facts(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [sanitize_facts(x, depth + 1) for x in obj[:20]]
    if isinstance(obj, str):
        return _short(obj)
    return obj


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class HttpJsonAdapter:
    """Adapter HTTP/JSON. Lihat docstring modul untuk kontrak lengkap.

    base_url  : "http://127.0.0.1:PORT[/prefix]"
    actions   : {nama_aksi: {"kind": str, "target": str|None, "args": dict}}
                = capabilities adapter.
    allowed_actions : subset actions yang boleh dikirim (default semua).
    timeout_s : batas waktu nyata total per request.
    headers   : header tambahan (mis. versi API). Tidak pernah dicatat di
                detail/facts; tetap jangan taruh secret tanpa kebutuhan.
    clock     : WAJIB jam yang sama dengan Executor (default RealClock).
    """

    def __init__(self, base_url: str, actions: Mapping[str, Mapping[str, Any]], *,
                 allowed_actions: Iterable[str] | None = None, timeout_s: float = 0.5,
                 state_path: str = "/state", actions_path: str = "/actions",
                 headers: Mapping[str, str] | None = None, send_precondition: bool = True,
                 clock: Clock | None = None, allow_remote: bool = False):
        parts = urlsplit(base_url)
        if parts.scheme != "http":
            raise ValueError("hanya skema http:// yang didukung (tanpa TLS)")
        if not parts.hostname or parts.port is None:
            raise ValueError("base_url wajib berisi host dan port eksplisit")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("base_url tidak boleh berisi query/fragment/kredensial")
        if not allow_remote and not _is_loopback(parts.hostname):
            raise ValueError(f"host {parts.hostname!r} bukan loopback; "
                             "pakai allow_remote=True hanya dengan izin eksplisit")
        if not (_is_num(timeout_s) and timeout_s > 0):
            raise ValueError("timeout_s wajib angka > 0")
        self.host, self.port = parts.hostname, parts.port
        prefix = parts.path.rstrip("/")
        for p in (state_path, actions_path):
            if not p.startswith("/") or any(c in p for c in "\r\n "):
                raise ValueError(f"path tidak valid: {p!r}")
        self.state_path, self.actions_path = prefix + state_path, prefix + actions_path
        self.timeout_s = float(timeout_s)
        self.send_precondition = bool(send_precondition)
        self.clock: Clock = clock or RealClock()

        self._actions: dict[str, dict[str, Any]] = {}
        for name, spec in actions.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("nama aksi wajib string tidak kosong")
            if not isinstance(spec, Mapping) or not isinstance(spec.get("kind"), str) \
                    or not spec["kind"].strip():
                raise ValueError(f"aksi {name!r}: 'kind' wajib string tidak kosong")
            if set(spec) - {"kind", "target", "args"}:
                raise ValueError(f"aksi {name!r}: kunci tidak dikenal {sorted(set(spec) - {'kind', 'target', 'args'})}")
            target, args = spec.get("target"), spec.get("args", {})
            if target is not None and not isinstance(target, str):
                raise ValueError(f"aksi {name!r}: 'target' wajib string atau None")
            if not isinstance(args, Mapping):
                raise ValueError(f"aksi {name!r}: 'args' wajib objek")
            json.dumps(dict(args), allow_nan=False)  # wajib bisa diserialisasi
            self._actions[name] = {"kind": spec["kind"], "target": target, "args": dict(args)}
        self._caps = frozenset(self._actions)
        allowed = self._caps if allowed_actions is None else frozenset(allowed_actions)
        if not allowed <= self._caps:
            raise ValueError(f"allowed_actions di luar actions: {sorted(allowed - self._caps)}")
        self.allowed = allowed

        hdrs = []
        for k, v in (headers or {}).items():
            if not _HEADER_NAME_RE.match(str(k)) or any(c in str(v) for c in "\r\n\0"):
                raise ValueError(f"header tidak valid: {k!r}")
            if k.lower() in ("host", "content-length", "connection", "transfer-encoding"):
                raise ValueError(f"header {k!r} diatur adapter")
            hdrs.append(f"{k}: {v}")
        self._extra_headers = hdrs
        hostport = f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"
        self._host_header = hostport

        self._lock = threading.Lock()          # satu request in-flight
        self._sock_lock = threading.Lock()     # melindungi _inflight
        self._inflight: socket.socket | None = None
        self._closed = threading.Event()
        self._session = os.urandom(4).hex()
        self._seq = 0
        self._n_act = 0
        self._watermark = -math.inf            # captured_at terakhir yang dilaporkan
        self._watermark_good = False           # watermark berasal dari snapshot sah?
        self._last_server_seq: int | None = None
        self._act_sent_at: float | None = None
        self._act_seq: int | None = None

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
                status, data = self._request("GET", self.state_path, None)
            except _TransportError as e:
                return self._unknown(seq, t0, e.code, e.msg)
            t_recv = self.clock.now()
            rtt_ms = round((t_recv - t0) * 1000, 3)
            if status != 200:
                return self._unknown(seq, t0, "http_status", f"GET state -> HTTP {status}",
                                     http_status=status)
            try:
                payload = loads_strict(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                return self._unknown(seq, t0, "bad_json", f"JSON state tidak valid: {e}")
            parsed = self._parse_state(payload)
            if isinstance(parsed, str):
                return self._unknown(seq, t0, "bad_payload", parsed)
            state, conf, server_seq, age, facts, detail = parsed

            if server_seq is not None and self._last_server_seq is not None \
                    and server_seq < self._last_server_seq:
                old = self._last_server_seq
                if t_recv - age < self._watermark:   # snapshot lama, bukan restart
                    return self._unknown(seq, t0, "out_of_order",
                                         f"snapshot lama (seq server {server_seq} < {old}, "
                                         f"umur {age:.3f}s)", server_seq=server_seq)
                self._last_server_seq, self._act_seq = server_seq, None
                return self._unknown(seq, t0, "server_seq_regressed",
                                     f"seq server mundur {old} -> {server_seq} "
                                     "(server restart?); kontinuitas state putus",
                                     server_seq=server_seq)
            captured = t_recv - age
            if server_seq is not None and self._act_seq is not None:
                if server_seq >= self._act_seq:
                    captured = max(captured, self._act_sent_at)
                else:
                    captured = min(captured, math.nextafter(self._act_sent_at, -math.inf))
            if captured < self._watermark:
                not_older = (server_seq is not None and self._watermark_good
                             and self._last_server_seq is not None
                             and server_seq >= self._last_server_seq)
                if not not_older:
                    return self._unknown(seq, t0, "out_of_order",
                                         f"snapshot (umur {age:.3f}s) lebih tua dari "
                                         "observasi sebelumnya", server_seq=server_seq)
                captured = self._watermark
            self._watermark, self._watermark_good = captured, True
            if server_seq is not None:
                self._last_server_seq = server_seq
            facts["http"] = {"server_seq": server_seq, "age_s": age, "rtt_ms": rtt_ms}
            return Observation(state=state, captured_at=captured, seq=seq, confidence=conf,
                               facts=facts, detail=detail)

    def act(self, action: Action) -> ActResult:
        with self._lock:
            name = action.name
            if self._closed.is_set():
                return ActResult(False, self.clock.now(), "adapter sudah ditutup; aksi tidak terkirim")
            if name not in self.allowed:
                return ActResult(False, self.clock.now(),
                                 f"ditolak: {name!r} di luar allowlist adapter (tidak dikirim)")
            spec = self._actions[name]
            self._n_act += 1
            body: dict[str, Any] = {**spec, "request_id": f"{self._session}-{self._n_act}"}
            if self.send_precondition and action.rule_state:
                body["if_state"] = action.rule_state
            raw = json.dumps(body, allow_nan=False).encode("utf-8")
            self._act_seq = self._act_sent_at = None  # tidak diketahui sampai terkonfirmasi
            try:
                status, data = self._request("POST", self.actions_path, raw)
            except _TransportError as e:
                tail = ("aksi MUNGKIN sudah diterapkan server (efek tidak diketahui)"
                        if e.sent else "aksi tidak terkirim")
                return ActResult(False, self.clock.now(), f"{e.code}: {e.msg}; {tail}")
            t = self.clock.now()
            try:
                payload = loads_strict(data.decode("utf-8")) if data else None
            except (UnicodeDecodeError, ValueError):
                payload = None
            err = payload.get("error") if isinstance(payload, dict) else None
            if status == 409:
                return ActResult(False, t, f"HTTP 409 ditolak server tanpa efek: {_short(err)}")
            if not 200 <= status < 300:
                return ActResult(False, t, f"HTTP {status} ({_short(err)}); "
                                           "efek tidak dijamin nol")
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                return ActResult(False, t, f"HTTP {status} tanpa {{\"ok\": true}}; "
                                           "efek tidak diketahui")
            sseq = payload.get("seq")
            self._act_sent_at = t
            self._act_seq = sseq if isinstance(sseq, int) and not isinstance(sseq, bool) \
                and sseq >= 0 else None
            return ActResult(True, t, f"HTTP {status} seq={self._act_seq}")

    def close(self) -> None:
        """Idempoten. Memutus request in-flight agar thread pemanggil kembali."""
        self._closed.set()
        with self._sock_lock:
            s = self._inflight
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def __enter__(self) -> "HttpJsonAdapter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------- internal

    def _unknown(self, seq: int, t0: float, code: str, msg: str, **extra: Any) -> Observation:
        captured = max(t0, self._watermark)
        self._watermark, self._watermark_good = captured, False
        return Observation(state=UNKNOWN, captured_at=captured, seq=seq, confidence=0.0,
                           facts={"error": code, **extra}, detail=_short(msg))

    @staticmethod
    def _parse_state(p: Any):
        """Tuple hasil parse, atau string alasan bila payload cacat."""
        if not isinstance(p, dict):
            return "payload state wajib objek JSON"
        state = p.get("state")
        if not isinstance(state, str) or not _STATE_RE.match(state):
            return f"state tidak valid: {_short(state)!r}"
        conf = p.get("confidence", 1.0)
        if not _is_num(conf) or not 0 <= conf <= 1:
            return f"confidence tidak valid: {conf!r}"
        sseq = p.get("seq")
        if sseq is not None and (not isinstance(sseq, int) or isinstance(sseq, bool) or sseq < 0):
            return f"seq server tidak valid: {sseq!r}"
        if "age_s" in p and "captured_at_offset" in p:
            return "age_s dan captured_at_offset tidak boleh bersamaan"
        if "age_s" in p:
            age = p["age_s"]
            if not _is_num(age) or age < 0:
                return f"age_s wajib angka >= 0: {age!r}"
        elif "captured_at_offset" in p:
            off = p["captured_at_offset"]
            if not _is_num(off) or off > 0:
                return f"captured_at_offset wajib angka <= 0: {off!r}"
            age = -off
        else:
            age = 0.0
        facts = p.get("facts", {})
        if not isinstance(facts, dict):
            return "facts wajib objek"
        facts = sanitize_facts(facts)
        if len(json.dumps(facts)) > MAX_FACTS_BYTES:
            facts = {"_dipotong": True, "kunci": sorted(facts)[:20]}
        detail = p.get("detail", "")
        detail = _short(detail) if isinstance(detail, str) else ""
        return state, float(conf), sseq, float(age), facts, detail

    def _request(self, method: str, path: str, body: bytes | None) -> tuple[int, bytes]:
        if self._closed.is_set():
            raise _TransportError("closed", "adapter sudah ditutup")
        deadline = time.monotonic() + self.timeout_s
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        except TimeoutError:
            raise _TransportError("timeout", f"connect > {self.timeout_s}s") from None
        except OSError as e:
            raise _TransportError("connection", f"koneksi gagal: {type(e).__name__}") from None
        with self._sock_lock:
            if self._closed.is_set():
                sock.close()
                raise _TransportError("closed", "adapter ditutup")
            self._inflight = sock
        sent = False
        try:
            lines = [f"{method} {path} HTTP/1.1", f"Host: {self._host_header}",
                     "User-Agent: live-executor-http-adapter/1", "Accept: application/json",
                     "Connection: close", *self._extra_headers]
            if body is not None:
                lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
            req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + (body or b"")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("tenggat habis sebelum kirim")
            sock.settimeout(remaining)
            sock.sendall(req)
            sent = True
            resp = http.client.HTTPResponse(
                _SockShim(_DeadlineReader(sock, deadline, MAX_RESPONSE_BYTES)), method=method)
            resp.begin()
            return resp.status, resp.read()
        except _TooLarge as e:
            raise _TransportError("too_large", str(e), sent=sent) from None
        except TimeoutError:
            code = "closed" if self._closed.is_set() else "timeout"
            raise _TransportError(code, f"{method} > {self.timeout_s}s (waktu nyata)",
                                  sent=sent) from None
        except (http.client.HTTPException, OSError, ValueError) as e:
            if self._closed.is_set():
                code = "closed"
            elif isinstance(e, (http.client.RemoteDisconnected, OSError)):
                code = "connection"
            else:
                code = "http_protocol"
            raise _TransportError(code, f"{type(e).__name__}: {_short(e)}", sent=sent) from None
        finally:
            with self._sock_lock:
                self._inflight = None
            try:
                sock.close()
            except OSError:
                pass


def parse_state_payload(p: Any):
    """Parser payload state bersama (dipakai juga CliJsonAdapter): tuple
    (state, confidence, server_seq, age_s, facts_tersaring, detail) atau
    string alasan bila payload cacat."""
    return HttpJsonAdapter._parse_state(p)
