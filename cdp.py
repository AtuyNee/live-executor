"""Klien Chrome DevTools Protocol lewat --remote-debugging-pipe, stdlib saja.

Dipakai BrowserAdapter. Tidak ada port TCP DevTools sama sekali: Chromium
membaca perintah dari fd 3 dan menulis balasan/event ke fd 4. Adapter memberi
keduanya SATU ujung socketpair Unix (lihat browser_adapter.ChromiumProcess),
ujung lainnya dipegang proses ini. Akibatnya:

- Hanya proses induk yang memegang fd yang bisa mengendalikan browser; proses
  lokal lain (uid apa pun) dan halaman web tidak punya jalur ke DevTools.
- Bila proses induk mati (termasuk SIGKILL), kernel menutup socket, Chromium
  membaca EOF dan keluar sendiri (diukur ~0,1 s di lingkungan pengembangan) — tidak ada browser
  yatim yang tetap bisa dikendalikan.

Format kawat: setiap pesan JSON diakhiri satu byte NUL. Satu koneksi browser;
perintah halaman dikirim lewat sesi `Target.attachToTarget(flatten=true)` dengan
field `sessionId`.

Sengaja kecil dan sinkron:
- Tidak ada thread pembaca. Socket hanya dibaca di dalam `call()` / `drain()`,
  sehingga urutan pesan deterministik. Event yang tiba saat tidak ada pemanggil
  menunggu di buffer kernel sampai panggilan berikutnya.
- Setiap operasi memakai TENGGAT TOTAL (time.monotonic). Pesan masuk yang
  terpotong tenggat tetap di buffer dan dilanjutkan panggilan berikutnya.
  Pesan KELUAR yang terpotong tenggat merusak stream, jadi transport langsung
  ditandai tertutup (gagal tertutup, bukan desinkron diam-diam).
- Batas ukuran pesan (default 8 MiB).
- Balasan dengan id yang tidak ditunggu (mis. balasan untuk panggilan yang
  sudah timeout) dibuang dan dihitung, tidak pernah dikira balasan baru.
- Event dari sesi lain dibuang dan dihitung.
- close() aman dari thread lain: shutdown() membangunkan recv yang sedang
  menunggu tanpa membebaskan nomor fd di tengah pemakaian.

Batas: satu pemanggil sekaligus (pemanggil wajib memegang lock sendiri).
"""
from __future__ import annotations

import json
import socket
import time
from typing import Any, Callable, Iterable

MAX_MESSAGE_BYTES = 8 * 1024 * 1024


class TransportError(Exception):
    """Kesalahan koneksi/protokol pipa DevTools. code: connection|protocol|closed|too_large."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


class CDPError(Exception):
    """Balasan error dari Chromium untuk satu perintah CDP."""

    def __init__(self, method: str, error: Any):
        msg = error.get("message", "") if isinstance(error, dict) else str(error)
        super().__init__(f"{method}: {msg}")
        self.method, self.message = method, str(msg)
        self.code = error.get("code") if isinstance(error, dict) else None


class CDPInterrupted(Exception):
    """Menunggu balasan dihentikan karena event penting tiba (mis. dialog JS)."""

    def __init__(self, method: str, params: dict):
        super().__init__(method)
        self.method, self.params = method, params


def _remaining(deadline: float) -> float:
    r = deadline - time.monotonic()
    if r <= 0:
        raise TimeoutError("tenggat habis")
    return r


class PipeTransport:
    """Pesan teks dipisah NUL di atas satu socket stream (ujung induk socketpair)."""

    def __init__(self, sock: socket.socket, max_message: int = MAX_MESSAGE_BYTES):
        self.sock = sock
        self.max_message = max_message
        self._buf = bytearray()
        self._scan = 0
        self.closed = False

    def send_text(self, text: str, deadline: float) -> None:
        if self.closed:
            raise TransportError("closed", "pipa DevTools sudah ditutup")
        data = text.encode("utf-8")
        if b"\0" in data:
            raise TransportError("protocol", "pesan keluar berisi NUL")
        payload = memoryview(data + b"\0")
        sent = 0
        try:
            while sent < len(payload):
                self.sock.settimeout(_remaining(deadline))
                sent += self.sock.send(payload[sent:])
        except TimeoutError:
            if sent:
                self.closed = True
                raise TransportError("connection", "pesan keluar terpotong tenggat; "
                                                   "pipa ditutup agar stream tidak desinkron") from None
            raise
        except OSError as e:
            self.closed = True
            raise TransportError("connection", f"kirim gagal: {type(e).__name__}") from None

    def _fill(self, deadline: float) -> None:
        try:
            self.sock.settimeout(_remaining(deadline))
            chunk = self.sock.recv(65536)
        except TimeoutError:
            raise
        except BlockingIOError:
            raise TimeoutError("tidak ada data") from None
        except OSError as e:
            self.closed = True
            raise TransportError("connection", f"terima gagal: {type(e).__name__}") from None
        if not chunk:
            self.closed = True
            raise TransportError("connection", "pipa ditutup peer (EOF)")
        self._buf += chunk

    def recv_text(self, deadline: float) -> str:
        """Pesan berikutnya. TimeoutError bila tenggat habis (buffer tetap utuh)."""
        while True:
            i = self._buf.find(b"\0", self._scan)
            if i >= 0:
                raw = bytes(self._buf[:i])
                del self._buf[:i + 1]
                self._scan = 0
                return raw.decode("utf-8", errors="replace")
            self._scan = len(self._buf)
            if len(self._buf) > self.max_message:
                self.closed = True
                raise TransportError("too_large", f"pesan > {self.max_message} byte")
            if self.closed:
                raise TransportError("closed", "pipa DevTools sudah ditutup")
            self._fill(deadline)

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class CDPSession:
    """Koneksi CDP browser + satu sesi halaman (flatten). Panggilan sinkron berurutan.

    `session_id` None = perintah tingkat browser. Setelah attach, set
    `session_id`; `call(..., browser=True)` tetap mengirim tanpa sesi.
    on_event(method, params) dipanggil untuk event sesi halaman dan event
    tingkat browser (tanpa sessionId). `call(..., interrupt_on={...})` berhenti
    menunggu (CDPInterrupted) bila salah satu event itu tiba; balasan yang
    datang belakangan dibuang otomatis.
    """

    def __init__(self, transport: PipeTransport,
                 on_event: Callable[[str, dict], None] | None = None):
        self.transport = transport
        self.on_event = on_event
        self.session_id: str | None = None
        self._next_id = 0
        self.stale_replies = 0
        self.foreign_events = 0
        self.calls = 0

    @property
    def closed(self) -> bool:
        return self.transport.closed

    def _dispatch(self, msg: dict) -> str | None:
        method = msg.get("method")
        if not isinstance(method, str):
            return None
        sid = msg.get("sessionId")
        if sid is not None and sid != self.session_id:
            self.foreign_events += 1
            return None
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if self.on_event is not None:
            self.on_event(method, params)
        return method

    def _recv_json(self, deadline: float) -> dict | None:
        raw = self.transport.recv_text(deadline)
        try:
            msg = json.loads(raw)
        except ValueError:
            raise TransportError("protocol", "pesan CDP bukan JSON") from None
        return msg if isinstance(msg, dict) else None

    def call(self, method: str, params: dict | None = None, *, deadline: float,
             interrupt_on: Iterable[str] = (), browser: bool = False) -> dict:
        self._next_id += 1
        mid = self._next_id
        self.calls += 1
        stop = frozenset(interrupt_on)
        sid = None if browser else self.session_id
        if not browser and sid is None:
            raise TransportError("protocol", f"{method}: belum ada sesi halaman")
        out: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if sid is not None:
            out["sessionId"] = sid
        self.transport.send_text(json.dumps(out, separators=(",", ":")), deadline)
        while True:
            msg = self._recv_json(deadline)
            if msg is None:
                continue
            if "id" in msg:
                if msg["id"] != mid or msg.get("sessionId") != sid:
                    self.stale_replies += 1
                    continue
                if "error" in msg:
                    raise CDPError(method, msg["error"])
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
            m = self._dispatch(msg)
            if m is not None and m in stop:
                raise CDPInterrupted(m, msg.get("params") or {})

    def drain(self, budget_s: float = 0.0) -> int:
        """Proses semua pesan yang sudah ada tanpa menunggu (atau menunggu maksimal
        budget_s). Kembalikan jumlah event yang diteruskan."""
        n = 0
        deadline = time.monotonic() + max(budget_s, 0.0005)
        while True:
            try:
                msg = self._recv_json(deadline)
            except TimeoutError:
                return n
            if msg is None:
                continue
            if "id" in msg:
                self.stale_replies += 1
                continue
            if self._dispatch(msg) is not None:
                n += 1

    def close(self) -> None:
        self.transport.close()
