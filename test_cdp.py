"""Test unit cdp.py (transport pipa DevTools + sesi flatten) tanpa Chromium.

Peer palsu = ujung lain socketpair, ditulis/dibaca langsung oleh test, jadi
framing NUL, tenggat, balasan basi, dan event sesi asing bisa diuji
deterministik.
"""
from __future__ import annotations

import json
import socket
import threading
import time
import unittest

from cdp import CDPError, CDPInterrupted, CDPSession, PipeTransport, TransportError


def frame(obj) -> bytes:
    return json.dumps(obj).encode() + b"\0"


class PipeCase(unittest.TestCase):
    def setUp(self):
        self.mine, self.peer = socket.socketpair()
        self.addCleanup(self.peer.close)
        self.t = PipeTransport(self.mine, max_message=4096)
        self.addCleanup(self.t.close)

    def peer_read(self) -> list[dict]:
        self.peer.settimeout(2)
        buf = b""
        while not buf.endswith(b"\0"):
            buf += self.peer.recv(65536)
        return [json.loads(x) for x in buf.split(b"\0") if x]


class TestTransport(PipeCase):
    def test_framing_lintas_potongan_dan_pesan_berurutan(self):
        data = frame({"a": 1}) + frame({"b": "x" * 100})
        self.peer.sendall(data[:3])
        th = threading.Timer(0.05, lambda: self.peer.sendall(data[3:]))
        th.start()
        self.addCleanup(th.cancel)
        self.assertEqual(json.loads(self.t.recv_text(time.monotonic() + 2)), {"a": 1})
        self.assertEqual(json.loads(self.t.recv_text(time.monotonic() + 2))["b"], "x" * 100)

    def test_tenggat_masuk_tidak_merusak_buffer(self):
        data = frame({"z": 9})
        self.peer.sendall(data[:4])
        with self.assertRaises(TimeoutError):
            self.t.recv_text(time.monotonic() + 0.05)
        self.peer.sendall(data[4:])
        self.assertEqual(json.loads(self.t.recv_text(time.monotonic() + 1)), {"z": 9})

    def test_pesan_terlalu_besar_ditolak(self):
        self.peer.sendall(b"x" * 5000)
        with self.assertRaises(TransportError) as cm:
            self.t.recv_text(time.monotonic() + 1)
        self.assertEqual(cm.exception.code, "too_large")
        self.assertTrue(self.t.closed)

    def test_eof_peer(self):
        self.peer.close()
        with self.assertRaises(TransportError) as cm:
            self.t.recv_text(time.monotonic() + 1)
        self.assertEqual(cm.exception.code, "connection")

    def test_pesan_keluar_terpotong_tenggat_menutup_transport(self):
        # Peer tidak membaca: buffer socket penuh, kirim besar terpotong di tengah.
        self.mine.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        t = PipeTransport(self.mine, max_message=1 << 22)
        with self.assertRaises(TransportError) as cm:
            t.send_text("y" * (1 << 21), time.monotonic() + 0.2)
        self.assertEqual(cm.exception.code, "connection")
        self.assertTrue(t.closed)
        with self.assertRaises(TransportError):
            t.send_text("{}", time.monotonic() + 1)

    def test_nul_di_pesan_keluar_ditolak(self):
        with self.assertRaises(TransportError):
            self.t.send_text("a\0b", time.monotonic() + 1)

    def test_close_dari_thread_lain_membangunkan_recv(self):
        box = {}

        def rd():
            try:
                self.t.recv_text(time.monotonic() + 10)
            except Exception as e:  # noqa: BLE001
                box["e"] = e
        th = threading.Thread(target=rd)
        t0 = time.monotonic()
        th.start()
        time.sleep(0.1)
        self.t.close()
        th.join(3)
        self.assertFalse(th.is_alive())
        self.assertLess(time.monotonic() - t0, 2)
        self.assertIsInstance(box["e"], (TransportError, OSError))


class TestSession(PipeCase):
    def setUp(self):
        super().setUp()
        self.events = []
        self.s = CDPSession(self.t, on_event=lambda m, p: self.events.append((m, p)))

    def test_perintah_halaman_tanpa_sesi_ditolak(self):
        with self.assertRaises(TransportError):
            self.s.call("Runtime.evaluate", deadline=time.monotonic() + 1)

    def test_browser_vs_sesi_dan_balasan_basi_dibuang(self):
        self.s.session_id = "S1"
        # Panggilan 1 (browser) hanya menerima balasan id 1 TANPA sessionId; balasan id 1
        # bersesi (milik sesi halaman) tidak boleh dikira balasannya.
        self.peer.sendall(frame({"id": 1, "result": {"basi": True}, "sessionId": "S1"}))
        self.peer.sendall(frame({"id": 1, "result": {"ok": 1}}))
        r = self.s.call("Target.getTargets", deadline=time.monotonic() + 2, browser=True)
        self.assertEqual(r, {"ok": 1})
        self.assertEqual(self.s.stale_replies, 1)
        sent = self.peer_read()
        self.assertEqual(sent, [{"id": 1, "method": "Target.getTargets", "params": {}}])
        self.peer.sendall(frame({"id": 2, "result": {"v": 2}, "sessionId": "S1"}))
        self.assertEqual(self.s.call("Page.enable", deadline=time.monotonic() + 2), {"v": 2})
        self.assertEqual(self.peer_read()[0]["sessionId"], "S1")

    def test_event_sesi_asing_dibuang_event_sendiri_diteruskan(self):
        self.s.session_id = "S1"
        self.peer.sendall(frame({"method": "Page.javascriptDialogOpening", "params": {},
                                 "sessionId": "LAIN"})
                          + frame({"method": "Page.loadEventFired", "params": {"t": 1},
                                   "sessionId": "S1"})
                          + frame({"method": "Target.detachedFromTarget",
                                   "params": {"sessionId": "S1"}})
                          + frame({"id": 1, "result": {}, "sessionId": "S1"}))
        self.s.call("Page.enable", deadline=time.monotonic() + 2,
                    interrupt_on={"Page.javascriptDialogOpening"})   # asing: bukan interupsi
        self.assertEqual([m for m, _ in self.events],
                         ["Page.loadEventFired", "Target.detachedFromTarget"])
        self.assertEqual(self.s.foreign_events, 1)

    def test_interupsi_dan_error(self):
        self.s.session_id = "S1"
        self.peer.sendall(frame({"method": "Page.javascriptDialogOpening",
                                 "params": {"type": "alert"}, "sessionId": "S1"}))
        with self.assertRaises(CDPInterrupted) as cm:
            self.s.call("Runtime.evaluate", deadline=time.monotonic() + 2,
                        interrupt_on={"Page.javascriptDialogOpening"})
        self.assertEqual(cm.exception.params, {"type": "alert"})
        # Balasan evaluate yang tertunda datang belakangan -> basi, bukan balasan panggilan 2.
        self.peer.sendall(frame({"id": 1, "result": {"lama": 1}, "sessionId": "S1"})
                          + frame({"id": 2, "error": {"message": "No dialog", "code": -32000},
                                   "sessionId": "S1"}))
        with self.assertRaises(CDPError) as cm2:
            self.s.call("Page.handleJavaScriptDialog", deadline=time.monotonic() + 2)
        self.assertEqual(cm2.exception.message, "No dialog")
        self.assertEqual(self.s.stale_replies, 1)


if __name__ == "__main__":
    unittest.main()
