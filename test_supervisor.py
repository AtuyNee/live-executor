"""Test supervisor.py terhadap Daemon nyata (thread in-process, Unix socket nyata).

Fokus: ringkasan run/eskalasi terstruktur, berhenti saat goal/eskalasi, TIDAK ada
resolve otomatis, keputusan hanya diterapkan bila eksplisit dan ditujukan ke
eskalasi yang tepat."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import browser_adapter
import cli
import supervisor
from daemon import Daemon
from fixture_web import FixtureWebProcess
from supervisor import Decision, DecisionError, Supervisor

HERE = Path(__file__).resolve().parent
SENS = {"type": "sim", "scenario": "sensitive"}


class SupCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sock = str(self.root / "run" / "d.sock")
        self.d = Daemon(socket_path=self.sock, state_dir=self.root / "state",
                        cli_root=self.root / "cli")
        self.d.start()
        self.addCleanup(self.d.shutdown)
        self.sup = Supervisor(self.sock)

    def run_cli(self, *argv, stdin: str = "") -> tuple[int, list[dict]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = supervisor.main(["--socket", self.sock, *argv], stdin=io.StringIO(stdin))
        return rc, [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]

    def open_escalation(self) -> dict:
        rid, cur = self.sup.start_run("demo.json", SENS)
        s = self.sup.follow(rid, since=cur, timeout=15)
        self.assertEqual(s["kind"], "escalation")
        return s["escalation"]


class TestFollow(SupCase):
    def test_goal_berhenti_dengan_ringkasan(self):
        seen = []
        rid, cur = self.sup.start_run("demo.json", {"type": "sim", "scenario": "happy"})
        s = self.sup.follow(rid, since=cur, timeout=15, on_event=seen.append)
        self.assertEqual((s["kind"], s["status"], s["decision_required"]), ("goal", "goal", False))
        self.assertIsNone(s["escalation"])
        self.assertEqual(seen[0]["type"], "run_started")
        self.assertEqual(seen[-1]["type"], "run_finished")
        self.assertEqual(s["events_seen"], len(seen))
        self.assertEqual(s["transitions"][-1]["to"], "done")
        json.dumps(s)   # wajib JSON-able

    def test_eskalasi_sensitif_tidak_pernah_resolve_otomatis(self):
        pkt = self.open_escalation()
        self.assertTrue(pkt["sensitive"])
        self.assertEqual((pkt["code"], pkt["status"], pkt["state"]),
                         ("sensitive", "open", "session_expired"))
        self.assertEqual(pkt["allowed_decisions"], ["abort", "handled"])
        self.assertEqual(pkt["decision_template"]["escalation_id"], pkt["escalation_id"])
        # Masih terbuka setelah follow + pending; target tetap ditahan.
        self.assertEqual([p["escalation_id"] for p in self.sup.pending()], [pkt["escalation_id"]])
        with self.assertRaises(cli.DaemonError) as cm:
            self.sup.start_run("demo.json", SENS)
        self.assertEqual(cm.exception.status, 409)
        log = (self.root / "state" / "events.jsonl").read_text()
        self.assertNotIn("escalation_resolved", log)

    def test_follow_run_yang_sudah_selesai(self):
        rid, cur = self.sup.start_run("demo.json", {"type": "sim", "scenario": "happy"})
        self.sup.follow(rid, since=cur, timeout=15)
        s = self.sup.follow(rid, timeout=5)     # tanpa kursor: langsung ringkas
        self.assertEqual(s["kind"], "goal")

    def test_follow_tenggat_habis(self):
        rid, cur = self.sup.start_run("demo.json", {"type": "sim", "scenario": "happy",
                                                    "loading_s": 3})
        s = self.sup.follow(rid, since=cur, timeout=0.3)
        self.assertEqual((s["kind"], s["status"]), ("timeout", "running"))
        cli.request(self.sock, "POST", f"/runs/{rid}/stop", {})
        s = self.sup.follow(rid, timeout=5)
        self.assertEqual(s["kind"], "stopped")


class TestDecision(SupCase):
    def test_parse_ketat(self):
        ok = {"escalation_id": "esc-0123456789ab", "decision": "abort", "note": ""}
        self.assertEqual(Decision.parse(ok).decision, "abort")
        bad = [None, [], {**ok, "extra": 1}, {**ok, "escalation_id": "esc-1"},
               {**ok, "decision": "retry"}, {**ok, "decision": "handled", "note": "  "},
               {**ok, "note": "x" * 501}, {**ok, "note": 5}, {"decision": "abort"}]
        for b in bad:
            with self.assertRaises(DecisionError, msg=repr(b)):
                Decision.parse(b)
        with self.assertRaises(DecisionError):
            Decision.loads("{bukan json")

    def test_resolve_abort_eksplisit(self):
        pkt = self.open_escalation()
        out = self.sup.resolve(Decision(pkt["escalation_id"], "abort", "butuh pengguna"),
                               expect_code="sensitive")
        self.assertEqual(out["escalation"]["status"], "resolved")
        run = cli.request(self.sock, "GET", f"/runs/{pkt['run_id']}")["run"]
        self.assertEqual((run["status"], run["resolution"]), ("aborted", "aborted"))
        with self.assertRaises(DecisionError):   # dua kali ditolak sebelum menyentuh daemon
            self.sup.resolve(Decision(pkt["escalation_id"], "abort", ""))
        self.sup.start_run("demo.json", {"type": "sim", "scenario": "happy"})  # target lepas

    def test_resolve_handled_dan_kode_tidak_cocok(self):
        pkt = self.open_escalation()
        with self.assertRaises(DecisionError):
            self.sup.resolve(Decision(pkt["escalation_id"], "handled", "x"),
                             expect_code="unknown_state")
        self.assertEqual(self.sup.escalation(pkt["escalation_id"])["status"], "open")
        out = self.sup.resolve(Decision(pkt["escalation_id"], "handled", "pengguna menangani"))
        self.assertEqual(out["escalation"]["resolution"]["note"], "pengguna menangani")
        run = cli.request(self.sock, "GET", f"/runs/{pkt['run_id']}")["run"]
        self.assertEqual(run["resolution"], "handled")

    def test_resolve_hanya_menerima_decision(self):
        pkt = self.open_escalation()
        with self.assertRaises(DecisionError):
            self.sup.resolve({"escalation_id": pkt["escalation_id"], "decision": "abort"})


class TestCli(SupCase):
    def test_run_goal_exit_0(self):
        rc, lines = self.run_cli("run", "demo.json", "--sim", "happy")
        self.assertEqual(rc, 0)
        self.assertEqual([x["type"] for x in lines], ["run_started", "summary"])

    def test_run_eskalasi_tanpa_sumber_keputusan_exit_3(self):
        rc, lines = self.run_cli("run", "demo.json", "--sim", "sensitive")
        self.assertEqual(rc, 3)
        self.assertTrue(lines[-1]["decision_required"])
        self.assertEqual(len(self.sup.pending()), 1)

    def test_decide_stdin_id_salah_ditolak_lalu_decide_eksplisit(self):
        # Keputusan harus menyebut id; id belum diketahui sebelum run -> pakai keputusan salah dulu.
        rc, lines = self.run_cli("run", "demo.json", "--sim", "sensitive", "--decide-stdin",
                                 stdin=json.dumps({"escalation_id": "esc-000000000000",
                                                   "decision": "abort"}) + "\n")
        self.assertEqual(rc, 3)
        self.assertEqual(lines[-1]["type"], "decision_rejected")
        esc = lines[-2]["escalation"]
        self.assertEqual(self.sup.escalation(esc["escalation_id"])["status"], "open")
        rc, lines = self.run_cli("decide", esc["escalation_id"], "--decision", "abort",
                                 "--note", "keputusan supervisor", "--expect-code", "sensitive")
        self.assertEqual((rc, lines[-1]["type"]), (0, "resolved"))

    def test_decide_stdin_eof_tidak_resolve(self):
        rc, lines = self.run_cli("run", "demo.json", "--sim", "sensitive", "--decide-stdin")
        self.assertEqual(rc, 3)
        self.assertIn("EOF", lines[-1]["error"])
        self.assertEqual(len(self.sup.pending()), 1)

    def test_loop_subprocess_stdin(self):
        """Loop nyata: proses supervisor membaca paket, 'Muse' menjawab lewat stdin."""
        p = subprocess.Popen([sys.executable, str(HERE / "supervisor.py"), "--socket", self.sock,
                              "run", "demo.json", "--sim", "sensitive", "--decide-stdin"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            req = None
            for line in p.stdout:
                obj = json.loads(line)
                if obj["type"] == "decision_request":
                    req = obj["escalation"]
                    break
            self.assertIsNotNone(req)
            self.assertTrue(req["sensitive"])
            p.stdin.write(json.dumps({"escalation_id": req["escalation_id"], "decision": "abort",
                                      "note": "login wajib pengguna"}) + "\n")
            p.stdin.flush()
            rest = [json.loads(x) for x in p.stdout]
            self.assertEqual(p.wait(10), 5)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
            p.stdin.close()
            p.stdout.close()
        self.assertEqual(rest[-1]["type"], "resolved")
        self.assertEqual(self.sup.pending(), [])

    def test_decision_file(self):
        pkt = self.open_escalation()
        f = self.root / "keputusan.json"
        f.write_text(json.dumps({"escalation_id": pkt["escalation_id"], "decision": "handled",
                                 "note": "ditangani manual"}))
        os.chmod(f, 0o666)
        rc, lines = self.run_cli("decide", "--decision-file", str(f))
        self.assertEqual(rc, 7)                         # bisa ditulis orang lain -> ditolak
        self.assertEqual(self.sup.escalation(pkt["escalation_id"])["status"], "open")
        os.chmod(f, 0o600)
        rc, lines = self.run_cli("decide", "--decision-file", str(f))
        self.assertEqual((rc, lines[-1]["decision"]), (0, "handled"))
        link = self.root / "link.json"
        link.symlink_to(f)
        rc, _ = self.run_cli("decide", "--decision-file", str(link))
        self.assertEqual(rc, 7)

    def test_decision_file_fifo_ditolak_tanpa_hang(self):
        fifo = self.root / "antrian.json"
        os.mkfifo(fifo, 0o600)
        t0 = time.monotonic()
        with self.assertRaises(DecisionError):
            supervisor.read_decision_file(str(fifo), 0)
        self.assertLess(time.monotonic() - t0, 2)    # O_NONBLOCK: open tidak menunggu penulis

    def test_follow_eskalasi_yang_sudah_diresolve_exit_5_bukan_6(self):
        pkt = self.open_escalation()
        self.sup.resolve(Decision(pkt["escalation_id"], "abort", "uji"))
        rc, lines = self.run_cli("follow", pkt["run_id"], "--timeout", "5")
        self.assertEqual(rc, 5)
        self.assertEqual(lines[-1]["escalation"]["status"], "resolved")
        self.assertFalse(lines[-1]["decision_required"])

    def test_run_dengan_decision_file_ditunggu(self):
        f = self.root / "nanti.json"
        rc, lines = self.run_cli("run", "demo.json", "--sim", "sensitive",
                                 "--decision-file", str(f), "--decision-timeout", "0.3")
        self.assertEqual(rc, 3)                         # file tidak muncul -> tetap terbuka
        self.assertIn("tidak muncul", lines[-1]["error"])
        self.assertEqual(len(self.sup.pending()), 1)

    def test_pending_dan_show(self):
        pkt = self.open_escalation()
        rc, lines = self.run_cli("pending")
        self.assertEqual(rc, 0)
        self.assertEqual(lines[0]["escalations"][0]["escalation_id"], pkt["escalation_id"])
        rc, lines = self.run_cli("show", pkt["escalation_id"])
        self.assertEqual(lines[0]["escalation"]["code"], "sensitive")
        rc, lines = self.run_cli("show", "esc-ffffffffffff")
        self.assertEqual(rc, 1)


@unittest.skipUnless(os.access(browser_adapter.DEFAULT_CHROME, os.X_OK), "Chromium tidak tersedia")
class TestBrowserLoop(SupCase):
    def test_login_browser_paket_lalu_abort_eksplisit(self):
        with FixtureWebProcess() as fx:
            rid, cur = self.sup.start_run("browser-job.json", {
                "type": "browser", "profile": "fixture_web", "base_url": fx.variant_url("login")})
            s = self.sup.follow(rid, since=cur, timeout=30)
            self.assertEqual(s["kind"], "escalation", s["reason"])
            pkt = s["escalation"]
            self.assertTrue(pkt["sensitive"])
            self.assertEqual(pkt["state"], "login_required")
            self.assertEqual(pkt["last_observation"]["facts"]["url"], f"{fx.url}/v/login/review")
            self.assertNotIn("done", fx.pages())
            out = self.sup.resolve(Decision(pkt["escalation_id"], "abort",
                                            "login wajib pengguna; tidak dilanjutkan"),
                                   expect_code="sensitive")
            self.assertEqual(out["escalation"]["status"], "resolved")
        self.assertEqual(browser_adapter.processes_mentioning(f"{os.sep}le-browser-"), [])


if __name__ == "__main__":
    unittest.main()
