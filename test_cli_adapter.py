"""Test integrasi CliJsonAdapter terhadap fixture_cli.py sebagai subprocess
nyata (jam nyata, file state di direktori sementara per test)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import fixture_cli
from cli_adapter import CliJsonAdapter
from http_adapter import REDACTED
from kernel import Action, Executor, RealClock
from playbook import UNKNOWN, load_json_file, parse_playbook

PB_PATH = Path(__file__).resolve().parent / "playbooks" / "http-job.json"
ALL_APPLIED = ["open_job", "fill_details", "submit"]


def job_pb(**limits):
    obj = load_json_file(PB_PATH)
    obj["limits"].update(limits)
    return parse_playbook(obj, fixture_cli.ACTIONS)


def _gone(pid: int, timeout: float = 2.0) -> bool:
    """True bila proses tidak ada lagi atau tinggal zombie."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            st = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return True
        if st.rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.02)
    return False


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sf = Path(self.tmp.name) / "state.json"
        fixture_cli.init_state(self.sf)

    def faults(self, **f):
        self.cli("fault", json.dumps(f))

    def cli(self, *args):
        out = subprocess.run([sys.executable, "-I", fixture_cli.__file__, "--state",
                              str(self.sf), *args], capture_output=True, timeout=10)
        return json.loads(out.stdout or b"{}")

    def log(self):
        return self.cli("log")["actions"]

    def applied(self):
        return [a["action"] for a in self.log() if a["applied"]]

    def adapter(self, **kw):
        kw.setdefault("timeout_s", 0.8)
        st, acts = fixture_cli.fixture_commands(self.sf)
        a = CliJsonAdapter(st, acts, **kw)
        self.addCleanup(a.close)
        return a

    def run_pb(self, adapter=None, **limits):
        return Executor(adapter or self.adapter(), job_pb(**limits)).run()


class TestKonstruksi(CliCase):
    def test_argv_wajib_list_absolut_executable(self):
        st, acts = fixture_cli.fixture_commands(self.sf)
        bad = [
            ("python3 x.py status", acts),                 # string shell
            ([], acts),
            (["python3", "x.py"], acts),                   # relatif -> pencarian PATH
            (["/tidak/ada/python"], acts),
            ([sys.executable, "a\0b"], acts),
            (st, {"open job": acts["open_job"]}),          # nama aksi tidak valid
            (st, {"open_job": "rm -rf /"}),
        ]
        for status_argv, action_argv in bad:
            with self.subTest(status=status_argv, actions=list(action_argv)):
                with self.assertRaises(ValueError):
                    CliJsonAdapter(status_argv, action_argv)
        with self.assertRaises(ValueError):
            CliJsonAdapter(st, acts, allowed_actions={"hapus_semua"})
        with self.assertRaises(ValueError):
            CliJsonAdapter(st, acts, env={"A=B": "x"})
        with self.assertRaises(ValueError):
            CliJsonAdapter(st, acts, timeout_s=0)

    def test_capabilities(self):
        self.assertEqual(self.adapter().capabilities(), frozenset(fixture_cli.ACTIONS))


class TestJalur(CliCase):
    def test_goal_lewat_kernel(self):
        r = self.run_pb()
        self.assertEqual((r.status, r.code, r.state), ("goal", "goal", "done"), r.reason)
        self.assertEqual(self.applied(), ALL_APPLIED)
        self.assertEqual([a["if_state"] for a in self.log()],
                         ["home", "wizard_details", "wizard_confirm"])
        self.assertEqual(r.transitions[-1].to_state, "done")

    def test_observe_kontrak_waktu_dan_seq(self):
        a = self.adapter()
        t0 = RealClock().now()
        o1 = a.observe()
        o2 = a.observe()
        self.assertEqual(o1.state, "home")
        self.assertGreaterEqual(o1.captured_at, t0 - 0.01)
        self.assertLessEqual(o2.captured_at, RealClock().now())
        self.assertGreater(o2.seq, o1.seq)
        self.assertGreaterEqual(o2.captured_at, o1.captured_at)
        self.assertEqual(o1.facts["cli"]["exit"], 0)

    def test_sent_at_sebelum_observasi_berikut(self):
        a = self.adapter()
        r = a.act(Action("open_job", "home"))
        self.assertTrue(r.ok, r.detail)
        o = a.observe()
        self.assertGreaterEqual(o.captured_at, r.sent_at)   # bukti kausal sah
        self.assertIn(o.state, ("loading", "wizard_details"))

    def test_transien_loading_terlihat(self):
        self.faults(loading_s=0.4)
        r = self.run_pb()
        self.assertTrue(r.ok, r.reason)
        self.assertIn(("loading", "wizard_details", "tunggu"),
                      [(t.from_state, t.to_state, t.kind) for t in r.transitions])

    def test_popup_saat_masuk_wizard_ditangani(self):
        self.faults(popup_on_enter="wizard_details")
        r = self.run_pb()
        self.assertTrue(r.ok, r.reason)
        self.assertIn("dismiss_popup", self.applied())


class TestAllowlistDanPrasyarat(CliCase):
    def test_aksi_di_luar_allowlist_tidak_spawn(self):
        a = self.adapter(allowed_actions={"open_job"})
        n = a.spawned
        r = a.act(Action("submit", "wizard_confirm"))
        self.assertFalse(r.ok)
        self.assertIn("allowlist", r.detail)
        r = a.act(Action("hapus_semua", "home"))
        self.assertFalse(r.ok)
        self.assertEqual(a.spawned, n)       # tidak ada proses dijalankan
        self.assertEqual(self.log(), [])

    def test_prasyarat_gagal_exit3_tanpa_efek(self):
        a = self.adapter()
        r = a.act(Action("open_job", "wizard_details"))   # state sebenarnya home
        self.assertFalse(r.ok)
        self.assertIn("ditolak tanpa efek", r.detail)
        self.assertEqual(self.cli("log")["state"], "home")

    def test_rule_state_aneh_tidak_jadi_argumen(self):
        a = self.adapter()
        n = a.spawned
        r = a.act(Action("open_job", "home; rm -rf /"))
        self.assertFalse(r.ok)
        self.assertEqual(a.spawned, n)

    def test_kernel_tolak_allowlist_adapter_jadi_act_failed(self):
        r = self.run_pb(self.adapter(allowed_actions={"open_job", "fill_details",
                                                      "dismiss_popup"}))
        self.assertEqual(r.code, "act_failed")
        self.assertNotIn("submit", [a["action"] for a in self.log()])


class TestKegagalan(CliCase):
    def test_status_hang_dibunuh_dalam_timeout(self):
        self.faults(hang_s=20, scope="status")
        a = self.adapter(timeout_s=0.3)
        t = time.monotonic()
        o = a.observe()
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual((o.state, o.facts["error"]), (UNKNOWN, "timeout"))

    def test_hang_run_unknown_bukan_wedged(self):
        self.faults(hang_s=20, scope="status")
        t = time.monotonic()
        r = self.run_pb(self.adapter(timeout_s=0.3))
        self.assertEqual(r.code, "unknown_state", r.reason)
        self.assertLess(time.monotonic() - t, 1.5)

    def test_cucu_yang_memegang_pipa_ikut_dibunuh(self):
        pidfile = Path(self.tmp.name) / "child.pid"
        self.faults(spawn_child=str(pidfile), scope="status", count=1)
        o = self.adapter(timeout_s=0.5).observe()
        self.assertEqual(o.facts.get("error"), "timeout")   # pipa tak pernah EOF
        pid = int(pidfile.read_text())
        self.assertTrue(_gone(pid), f"cucu {pid} masih hidup")

    def test_act_hang_efek_tidak_diketahui(self):
        self.faults(hang_s=20, scope="act")
        a = self.adapter(timeout_s=0.3)
        t = time.monotonic()
        r = a.act(Action("open_job", "home"))
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertFalse(r.ok)
        self.assertIn("efek tidak diketahui", r.detail)

    def test_exit_nonzero_status_unknown(self):
        self.faults(exit_code=7, scope="status")
        o = self.adapter().observe()
        self.assertEqual((o.state, o.facts["error"], o.facts["exit"]), (UNKNOWN, "exit_status", 7))

    def test_exit_nonzero_act_gagal(self):
        self.faults(exit_code=9, scope="act")
        r = self.adapter().act(Action("open_job", "home"))
        self.assertFalse(r.ok)
        self.assertIn("exit 9", r.detail)

    def test_json_rusak(self):
        self.faults(bad_json=True, scope="status")
        o = self.adapter().observe()
        self.assertEqual(o.facts["error"], "bad_json")

    def test_output_banjir_dibatasi(self):
        self.faults(flood=500_000, scope="status")
        o = self.adapter(max_output=64 * 1024).observe()
        self.assertEqual(o.facts["error"], "too_large")

    def test_confidence_rendah_tidak_bertindak(self):
        self.faults(confidence=0.5, scope="status")
        r = self.run_pb()
        self.assertEqual(r.code, "low_confidence")
        self.assertEqual(self.log(), [])

    def test_snapshot_basi_tidak_bertindak(self):
        self.faults(stale_s=5, scope="status")
        r = self.run_pb()
        self.assertEqual(r.code, "stale")
        self.assertEqual(self.log(), [])

    def test_login_sensitif_submit_tidak_pernah_dikirim(self):
        self.faults(login_on_enter="wizard_confirm")
        r = self.run_pb()
        self.assertEqual(r.code, "sensitive")
        self.assertEqual(r.available_actions, ())
        self.assertNotIn("submit", [a["action"] for a in self.log()])

    def test_aksi_tanpa_efek_retry_lalu_no_transition(self):
        self.faults(ignore_actions=True)
        r = self.run_pb()
        self.assertEqual(r.code, "no_transition")
        self.assertEqual([a["action"] for a in self.log()], ["open_job", "open_job"])

    def test_state_file_hilang_unknown(self):
        os.unlink(self.sf)
        o = self.adapter().observe()
        self.assertEqual((o.state, o.facts["error"]), (UNKNOWN, "exit_status"))

    def test_seq_mundur_satu_unknown_lalu_pulih(self):
        a = self.adapter()
        a.act(Action("open_job", "home"))
        self.assertNotEqual(a.observe().state, UNKNOWN)
        fixture_cli.init_state(self.sf)          # "restart" lingkungan: seq kembali 0
        self.assertEqual(a.observe().facts.get("error"), "server_seq_regressed")
        self.assertEqual(a.observe().state, "home")


class TestKeamanan(CliCase):
    def test_env_daemon_tidak_diwariskan(self):
        os.environ["LIVE_EXEC_UJI_RAHASIA"] = "jangan-bocor"
        self.addCleanup(os.environ.pop, "LIVE_EXEC_UJI_RAHASIA", None)
        self.faults(echo_env=True, scope="status")
        o = self.adapter(env={"FIXTURE_MODE": "uji"}).observe()
        keys = o.facts["env_keys"]
        self.assertNotIn("LIVE_EXEC_UJI_RAHASIA", keys)
        self.assertIn("FIXTURE_MODE", keys)
        self.assertLessEqual(set(keys) - {"PATH", "LC_ALL", "FIXTURE_MODE", "LC_CTYPE"}, set())

    def test_facts_mirip_secret_disaring(self):
        self.faults(leak_secret=True, scope="status")
        o = self.adapter().observe()
        self.assertEqual(o.facts["session_token"], REDACTED)
        self.assertEqual(o.facts["profile"]["password"], REDACTED)

    def test_stderr_tidak_masuk_detail(self):
        self.faults(exit_code=5, scope="status")
        o = self.adapter().observe()
        self.assertNotIn("fault exit_code", o.detail + json.dumps(dict(o.facts)))
        self.assertGreater(o.facts["stderr_bytes"], 0)

    def test_close_membunuh_perintah_berjalan(self):
        import threading
        self.faults(hang_s=20, scope="status")
        a = self.adapter(timeout_s=10)
        box = {}
        th = threading.Thread(target=lambda: box.setdefault("o", a.observe()))
        th.start()
        time.sleep(0.3)
        t = time.monotonic()
        a.close()
        th.join(2)
        self.assertFalse(th.is_alive())
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual(box["o"].facts["error"], "closed")
        self.assertFalse(a.act(Action("open_job", "home")).ok)
        a.close()  # idempoten

    def test_macet_lebih_lama_dari_kernel_wedged_lalu_close_pulih(self):
        self.faults(hang_s=20, scope="status", count=1)
        a = self.adapter(timeout_s=5)
        ex = Executor(a, job_pb(observe_timeout_s=0.3))
        r = ex.run()
        self.assertEqual(r.code, "wedged")
        a.close()
        time.sleep(0.2)
        r2 = ex.run()
        self.assertNotEqual(r2.code, "wedged")   # thread sudah kembali


if __name__ == "__main__":
    unittest.main()
