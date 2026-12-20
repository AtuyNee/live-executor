"""Test integrasi HttpJsonAdapter terhadap fixture_server.py sebagai
subprocess nyata (port ephemeral loopback, jam nyata). Tiap test memakai
proses server sendiri agar terisolasi."""
from __future__ import annotations

import math
import threading
import time
import unittest
from pathlib import Path

from fixture_server import JOB_ACTIONS, FixtureProcess, free_port_closed
from http_adapter import REDACTED, HttpJsonAdapter
from kernel import Action, Executor, Observation
from playbook import UNKNOWN, load_json_file, parse_playbook

PB_PATH = Path(__file__).resolve().parent / "playbooks" / "http-job.json"


def job_pb(**limits):
    obj = load_json_file(PB_PATH)
    obj["limits"].update(limits)
    return parse_playbook(obj, JOB_ACTIONS)


class FixtureCase(unittest.TestCase):
    faults: dict | None = None

    def setUp(self):
        self.fx = FixtureProcess(faults=self.faults).start()
        self.addCleanup(self.fx.stop)

    def adapter(self, url=None, **kw):
        kw.setdefault("timeout_s", 0.5)
        a = HttpJsonAdapter(url or self.fx.url, JOB_ACTIONS, **kw)
        self.addCleanup(a.close)
        return a

    def run_pb(self, adapter=None, **limits):
        return Executor(adapter or self.adapter(), job_pb(**limits)).run()

    def applied(self):
        return [(a["kind"], a["target"]) for a in self.fx.log()["actions"] if a["applied"]]

    def attempts(self):
        return [a["target"] for a in self.fx.log()["actions"]]


ALL_APPLIED = [("click", "open_job"), ("fill", "details_form"), ("click", "submit")]


class TestJalurMulus(FixtureCase):
    def test_goal(self):
        r = self.run_pb()
        self.assertEqual((r.status, r.code), ("goal", "goal"), r.reason)
        self.assertEqual(r.state, "done")
        self.assertEqual(self.applied(), ALL_APPLIED)
        log = self.fx.log()["actions"]
        self.assertEqual([a["if_state"] for a in log], ["home", "wizard_details", "wizard_confirm"])
        self.assertEqual(len({a["request_id"] for a in log}), 3)
        self.assertEqual(r.transitions[-1].to_state, "done")

    def test_state_transien_terlihat(self):
        self.fx.control(faults={"loading_s": 0.3})
        r = self.run_pb()
        self.assertTrue(r.ok, r.reason)
        pairs = [(t.from_state, t.to_state, t.kind) for t in r.transitions]
        self.assertIn(("home", "loading", "aksi"), pairs)
        self.assertIn(("loading", "wizard_details", "tunggu"), pairs)

    def test_state_transien_terlewat_tetap_goal(self):
        self.fx.control(faults={"loading_s": 0, "submitting_s": 0})
        r = self.run_pb()
        self.assertTrue(r.ok, r.reason)
        states = {t.to_state for t in r.transitions}
        self.assertNotIn("loading", states)   # tidak pernah teramati
        self.assertEqual(self.applied(), ALL_APPLIED)

    def test_latency_umur_dilaporkan_dan_dikurangi(self):
        self.fx.control(faults={"latency_ms": 150, "scope": "state"})
        a = self.adapter(timeout_s=0.8)
        t_before = a.clock.now()
        o = a.observe()
        t_after = a.clock.now()
        self.assertEqual(o.state, "home")
        age = o.facts["http"]["age_s"]
        self.assertGreaterEqual(age, 0.14)
        self.assertLessEqual(o.captured_at, t_after - 0.14)
        self.assertGreaterEqual(o.captured_at, t_before - 0.01)
        r = self.run_pb(a)   # latensi 150 ms per observasi tetap < stale_after_s
        self.assertTrue(r.ok, r.reason)

    def test_bukti_pasca_aksi_kausal(self):
        a = self.adapter()
        base = a.observe()
        res = a.act(Action("open_job", "home"))
        self.assertTrue(res.ok, res.detail)
        o = a.observe()
        self.assertGreaterEqual(o.captured_at, res.sent_at)
        self.assertGreater(o.facts["http"]["server_seq"], base.facts["http"]["server_seq"])


class TestInterrupt(FixtureCase):
    def test_popup_ditangani_lalu_goal(self):
        self.fx.control(faults={"popup_on_enter": "wizard_details"})
        r = self.run_pb()
        self.assertTrue(r.ok, r.reason)
        self.assertTrue(any(t.kind == "interrupt" and t.from_state == "popup_notice"
                            for t in r.transitions), r.transitions)
        self.assertIn(("click", "popup_close"), self.applied())
        self.assertEqual(self.applied()[-1], ("click", "submit"))

    def test_prasyarat_if_state_menolak_aksi_basi(self):
        a = self.adapter()
        self.assertEqual(a.observe().state, "home")
        self.fx.control(inject="popup_notice")        # state berubah setelah observasi
        res = a.act(Action("open_job", "home"))
        self.assertFalse(res.ok)
        self.assertIn("409", res.detail)
        log = self.fx.log()
        self.assertEqual(log["state"], "popup_notice")
        self.assertEqual(log["actions"][-1]["result"], "precondition_failed")
        self.assertFalse(log["actions"][-1]["applied"])


class TestFault(FixtureCase):
    def test_http_500_eskalasi_tanpa_aksi(self):
        self.fx.control(faults={"status": 500, "scope": "state"})
        r = self.run_pb()
        self.assertEqual((r.status, r.code), ("escalate", "unknown_state"))
        self.assertEqual(r.last_observation.facts["error"], "http_status")
        self.assertEqual(r.last_observation.facts["http_status"], 500)
        self.assertIsNone(r.last_action)
        self.assertEqual(self.attempts(), [])

    def test_500_transien_ditoleransi_dengan_grace(self):
        self.fx.control(faults={"status": 500, "scope": "state", "count": 3})
        r = self.run_pb(unknown_grace_s=1.0)
        self.assertTrue(r.ok, r.reason)
        self.assertTrue(any(e["ev"] == "tak_dikenal" for e in r.events))

    def test_500_pada_aksi_act_failed(self):
        self.fx.control(faults={"status": 500, "scope": "actions"})
        r = self.run_pb()
        self.assertEqual(r.code, "act_failed")
        self.assertEqual((r.last_action, r.last_action_ok), ("open_job", False))
        self.assertIn("HTTP 500", r.reason)

    def test_hang_observe_timeout_adapter_eskalasi(self):
        self.fx.control(faults={"hang": True, "scope": "state"})
        t0 = time.monotonic()
        r = self.run_pb(self.adapter(timeout_s=0.3))
        dt = time.monotonic() - t0
        self.assertEqual(r.code, "unknown_state")
        self.assertEqual(r.last_observation.facts["error"], "timeout")
        self.assertLess(dt, 0.9)   # < observe_timeout_s kernel: bukan wedged

    def test_hang_aksi_efek_tidak_diketahui(self):
        self.fx.control(faults={"hang": True, "scope": "actions"})
        r = self.run_pb(self.adapter(timeout_s=0.3))
        self.assertEqual(r.code, "act_failed")
        self.assertIn("efek tidak diketahui", r.reason)
        self.assertEqual(r.last_action, "open_job")

    def test_hang_lebih_lama_dari_kernel_wedged_lalu_close_memulihkan(self):
        self.fx.control(faults={"hang": True, "scope": "state"})
        a = self.adapter(timeout_s=5.0)
        ex = Executor(a, job_pb(observe_timeout_s=0.3))
        r = ex.run()
        self.assertEqual(r.code, "wedged")
        stuck = ex._wedged[1]
        t0 = time.monotonic()
        a.close()                         # memutus socket in-flight
        stuck.join(2.0)
        self.assertFalse(stuck.is_alive())
        self.assertLess(time.monotonic() - t0, 1.0)
        r2 = ex.run()
        self.assertIn("pulih", [e["ev"] for e in r2.events])
        self.assertEqual(r2.code, "unknown_state")
        self.assertEqual(r2.last_observation.facts["error"], "closed")

    def test_server_mati(self):
        a = self.adapter()
        self.fx.kill()
        r = self.run_pb(a)
        self.assertEqual(r.code, "unknown_state")
        self.assertEqual(r.last_observation.facts["error"], "connection")
        res = a.act(Action("open_job", "home"))
        self.assertFalse(res.ok)
        self.assertIn("tidak terkirim", res.detail)

    def test_port_tanpa_pendengar(self):
        a = self.adapter(url=f"http://127.0.0.1:{free_port_closed()}")
        o = a.observe()
        self.assertEqual((o.state, o.facts["error"], o.confidence), (UNKNOWN, "connection", 0.0))

    def test_respons_basi_eskalasi_stale(self):
        self.fx.control(faults={"stale_s": 5.0, "scope": "state"})
        r = self.run_pb()
        self.assertEqual(r.code, "stale")
        self.assertEqual(self.attempts(), [])

    def test_json_rusak(self):
        self.fx.control(faults={"bad_json": True, "scope": "state"})
        r = self.run_pb()
        self.assertEqual(r.code, "unknown_state")
        self.assertEqual(r.last_observation.facts["error"], "bad_json")

    def test_koneksi_diputus_tanpa_respons(self):
        self.fx.control(faults={"drop": True, "scope": "state"})
        o = self.adapter().observe()
        self.assertEqual((o.state, o.facts["error"]), (UNKNOWN, "connection"))

    def test_confidence_rendah_eskalasi(self):
        self.fx.control(faults={"confidence": 0.5, "scope": "state"})
        r = self.run_pb()
        self.assertEqual(r.code, "low_confidence")

    def test_login_required_sensitif(self):
        self.fx.control(faults={"login_on_enter": "wizard_confirm"})
        r = self.run_pb()
        self.assertEqual((r.status, r.code, r.state), ("escalate", "sensitive", "login_required"))
        self.assertEqual(r.available_actions, ())
        self.assertNotIn(("click", "submit"), self.applied())
        self.assertNotIn("submit", self.attempts())

    def test_aksi_tanpa_efek_no_transition(self):
        self.fx.control(faults={"ignore_actions": True})
        r = self.run_pb()
        self.assertEqual(r.code, "no_transition")
        self.assertEqual(self.attempts(), ["open_job", "open_job"])  # 1 retry retry_safe

    def test_aksi_tak_diizinkan_ditolak_tanpa_jaringan(self):
        a = self.adapter(allowed_actions=["open_job", "fill_details", "dismiss_popup"])
        r = self.run_pb(a)
        self.assertEqual(r.code, "act_failed")
        self.assertEqual(r.last_action, "submit")
        self.assertIn("allowlist", r.reason)
        self.assertNotIn("submit", self.attempts())

    def test_aksi_asing_ditolak(self):
        a = self.adapter()
        res = a.act(Action("hapus_semua", "home"))
        self.assertFalse(res.ok)
        self.assertEqual(self.attempts(), [])

    def test_facts_secret_disaring(self):
        self.fx.control(faults={"leak_secret": True, "scope": "state"})
        o = self.adapter().observe()
        self.assertEqual(o.facts["session_token"], REDACTED)
        self.assertEqual(o.facts["profile"]["password"], REDACTED)
        self.assertEqual(o.facts["profile"]["name"], "uji")


class TestKontrakAdapter(FixtureCase):
    def assert_monotonic(self, obs):
        for p, q in zip(obs, obs[1:]):
            self.assertGreater(q.seq, p.seq)
            self.assertGreaterEqual(q.captured_at, p.captured_at)

    def test_seq_monoton_dan_captured_at_tidak_mundur_melewati_error(self):
        a = self.adapter(timeout_s=0.3)
        obs = [a.observe() for _ in range(3)]
        self.fx.control(faults={"status": 500, "scope": "state", "count": 1})
        obs.append(a.observe())
        obs += [a.observe() for _ in range(2)]
        self.fx.kill()
        obs += [a.observe() for _ in range(2)]
        self.assertTrue(all(isinstance(o, Observation) for o in obs))
        self.assert_monotonic(obs)
        self.assertEqual([o.state for o in obs],
                         ["home"] * 3 + [UNKNOWN] + ["home"] * 2 + [UNKNOWN] * 2)
        now = a.clock.now()
        self.assertTrue(all(o.captured_at <= now for o in obs))

    def test_snapshot_lebih_tua_tidak_dipoles_segar(self):
        a = self.adapter()
        o1 = a.observe()
        self.assertTrue(a.act(Action("open_job", "home")).ok)
        time.sleep(0.05)
        a.observe()
        # Snapshot 0,2 s lalu = sebelum aksi (seq server lebih kecil).
        self.fx.control(faults={"stale_s": 0.2, "scope": "state", "count": 1})
        o3 = a.observe()
        self.assertEqual((o3.state, o3.facts["error"]), (UNKNOWN, "out_of_order"))
        self.assertGreater(o3.seq, o1.seq)

    def test_seq_server_mundur_satu_unknown_lalu_pulih(self):
        a = self.adapter()
        self.assertTrue(a.act(Action("open_job", "home")).ok)
        o1 = a.observe()
        self.assertGreater(o1.facts["http"]["server_seq"], 0)
        self.fx.control(reset={"state": "home"})          # seq server kembali 0
        o2 = a.observe()
        self.assertEqual((o2.state, o2.facts["error"]), (UNKNOWN, "server_seq_regressed"))
        o3 = a.observe()
        self.assertEqual(o3.state, "home")
        self.assert_monotonic([o1, o2, o3])

    def test_close_idempoten(self):
        a = self.adapter()
        self.assertFalse(a.closed)
        a.close()
        a.close()
        self.assertTrue(a.closed)
        o = a.observe()
        self.assertEqual((o.state, o.facts["error"]), (UNKNOWN, "closed"))
        self.assertFalse(a.act(Action("open_job", "home")).ok)
        self.assertEqual(self.attempts(), [])
        with self.adapter() as b:
            b.observe()
        self.assertTrue(b.closed)

    def test_close_memutus_request_in_flight(self):
        self.fx.control(faults={"hang": True, "scope": "state"})
        a = self.adapter(timeout_s=5.0)
        box = {}
        th = threading.Thread(target=lambda: box.setdefault("o", a.observe()))
        th.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        a.close()
        th.join(2.0)
        self.assertFalse(th.is_alive())
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(box["o"].facts["error"], "closed")

    def test_capabilities_dan_validasi_konstruktor(self):
        a = self.adapter()
        self.assertEqual(a.capabilities(), frozenset(JOB_ACTIONS))
        self.assertEqual(a.allowed, frozenset(JOB_ACTIONS))
        bad = [
            dict(base_url="http://10.1.2.3:80"),                  # bukan loopback
            dict(base_url="http://example.com:80"),
            dict(base_url="https://127.0.0.1:443"),               # TLS tidak didukung
            dict(base_url="http://127.0.0.1"),                    # port wajib
            dict(base_url="http://user:pw@127.0.0.1:1"),          # kredensial di URL
            dict(allowed_actions=["open_job", "rm_rf"]),          # allowlist > capabilities
            dict(headers={"X-A": "b\r\nInjected: 1"}),            # header injection
            dict(timeout_s=0),
            dict(timeout_s=math.nan),
        ]
        for kw in bad:
            kw.setdefault("base_url", self.fx.url)
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                HttpJsonAdapter(kw.pop("base_url"), JOB_ACTIONS, **kw)
        with self.assertRaises(ValueError):
            HttpJsonAdapter(self.fx.url, {"x": {"target": "t"}})   # kind wajib
        HttpJsonAdapter("http://[::1]:9", JOB_ACTIONS)               # loopback IPv6 boleh
        HttpJsonAdapter("http://localhost:9", JOB_ACTIONS)

    def test_playbook_ditolak_bila_aksi_di_luar_capabilities(self):
        from playbook import PlaybookError
        a = HttpJsonAdapter(self.fx.url, {k: v for k, v in JOB_ACTIONS.items() if k != "submit"})
        with self.assertRaises(PlaybookError):
            Executor(a, job_pb())


class TestParsePayload(unittest.TestCase):
    """Validasi payload /state tanpa jaringan."""

    P = staticmethod(HttpJsonAdapter._parse_state)

    def test_tolak_payload_cacat(self):
        bad = [[], {"state": ""}, {"state": "a b"}, {"state": "x" * 65}, {"state": 3},
               {"state": "a", "confidence": 1.5}, {"state": "a", "confidence": True},
               {"state": "a", "seq": -1}, {"state": "a", "seq": 1.5},
               {"state": "a", "age_s": -0.1}, {"state": "a", "captured_at_offset": 0.2},
               {"state": "a", "age_s": 0.1, "captured_at_offset": -0.1},
               {"state": "a", "facts": []}]
        for p in bad:
            with self.subTest(p=p):
                self.assertIsInstance(self.P(p), str)

    def test_terima_payload_sah(self):
        st, conf, seq, age, facts, _ = self.P({"state": "home"})
        self.assertEqual((st, conf, seq, age), ("home", 1.0, None, 0.0))
        st, conf, seq, age, facts, _ = self.P({"state": "a", "confidence": 0.7, "seq": 4,
                                               "captured_at_offset": -0.25})
        self.assertEqual((conf, seq, age), (0.7, 4, 0.25))
        *_, facts, _ = self.P({"state": "a", "facts": {"k": "v" * 5000}})
        self.assertLess(len(facts["k"]), 300)


if __name__ == "__main__":
    unittest.main()
