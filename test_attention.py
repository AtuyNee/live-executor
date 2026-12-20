"""Test kanal attention multi-run + jalur event kernel di luar lock daemon."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

import cli
from daemon import Daemon
from supervisor import Supervisor


class AttentionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sock = str(root / "run" / "d.sock")
        self.d = Daemon(socket_path=self.sock, state_dir=root / "state",
                        cli_root=root / "cli")
        self.d.start()
        self.addCleanup(self.d.shutdown)

    def req(self, method, path, body=None):
        return cli.request(self.sock, method, path, body, 10)

    def start(self, scenario, target):
        return self.req("POST", "/runs", {
            "playbook": "demo.json",
            "adapter": {"type": "sim", "scenario": scenario, "target": target},
        })["run"]["run_id"]

    def test_attention_kosong_dan_ringkasan(self):
        out = self.req("GET", "/attention")
        self.assertEqual(out["attention"], [])
        self.assertEqual(out["summary"]["open_escalations"], 0)
        self.assertEqual(out["summary"]["active_count"], 0)

    def test_attention_urut_prioritas_lalu_usia_tanpa_resolve(self):
        # unknown (prioritas 2) dibuka lebih dulu, sensitive (0) menyusul;
        # attention wajib menaruh sensitive di depan dan tidak me-resolve apa pun.
        r1 = self.start("unknown", "sim:att-unknown")
        cli.wait_run(self.sock, r1, 15)
        r2 = self.start("sensitive", "sim:att-sensitive")
        cli.wait_run(self.sock, r2, 15)
        out = Supervisor(self.sock).attention()
        self.assertEqual([e["code"] for e in out["escalations"]],
                         ["sensitive", "unknown_state"])
        self.assertEqual([e["priority"] for e in out["escalations"]], [0, 2])
        self.assertTrue(all(e["age_s"] >= 0 for e in out["escalations"]))
        self.assertEqual(out["summary"]["open_escalations"], 2)
        # Masih terbuka: attention hanya membaca.
        self.assertEqual(len(self.req("GET", "/escalations")["escalations"]), 2)

    def test_attention_long_poll_bangun_saat_eskalasi(self):
        result = {}

        def watch():
            result.update(Supervisor(self.sock).attention(wait=10))

        th = threading.Thread(target=watch)
        th.start()
        time.sleep(0.2)
        rid = self.start("sensitive", "sim:att-wake")
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual([e["run_id"] for e in result["escalations"]], [rid])

    def test_kernel_append_lambat_tidak_menahan_status(self):
        # L1: log.append yang lambat di jalur kernel tidak boleh memegang
        # lock daemon; /status tetap cepat selama append berjalan.
        orig = self.d.log.append
        entered = threading.Event()

        def slow_append(*args, **kwargs):
            entered.set()
            time.sleep(0.6)
            return orig(*args, **kwargs)

        self.d.log.append = slow_append
        try:
            th = threading.Thread(target=self.d._on_kernel,
                                  args=("run-000000000000", "sha",
                                        {"ev": "observasi", "state": "x"}))
            th.start()
            self.assertTrue(entered.wait(2))
            t0 = time.monotonic()
            self.assertTrue(self.d.status()["ok"])
            self.assertLess(time.monotonic() - t0, 0.25)
            th.join(2)
        finally:
            self.d.log.append = orig


if __name__ == "__main__":
    unittest.main()
