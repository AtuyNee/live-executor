"""Test daemon perantara live (Unix socket HTTP) dan cli.py.

Sebagian besar menjalankan Daemon di dalam proses (thread server nyata,
socket nyata, jam nyata); test restart memakai subprocess daemon.py yang
dibunuh SIGKILL; test cli.py memanggil cli.py sebagai subprocess."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import browser_adapter
import demo
import cli
import fixture_cli
from daemon import Daemon
from fixture_server import FixtureProcess
from fixture_web import FixtureWebProcess

HERE = Path(__file__).resolve().parent
PB_DIR = HERE / "playbooks"
DEMO_SHA = hashlib.sha256((PB_DIR / "demo.json").read_bytes()).hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


class DaemonCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sock = str(self.root / "run" / "d.sock")
        self.state = self.root / "state"
        self.d = self.make_daemon()

    def make_daemon(self, sock=None, state=None, **kw):
        kw.setdefault("cli_root", self.root / "cli")
        d = Daemon(socket_path=sock or self.sock, state_dir=state or self.state, **kw)
        try:
            d.start()
        except BaseException:
            d.shutdown()
            raise
        self.addCleanup(d.shutdown)
        return d

    def req(self, method, path, body=None, sock=None, timeout=10):
        return cli.request(sock or self.sock, method, path, body, timeout)

    def err(self, method, path, body=None, sock=None) -> tuple[int, dict]:
        with self.assertRaises(cli.DaemonError) as cm:
            self.req(method, path, body, sock)
        return cm.exception.status, cm.exception.body

    def start(self, spec=None, playbook="demo.json", sock=None) -> str:
        spec = spec or {"type": "sim", "scenario": "happy"}
        return self.req("POST", "/runs", {"playbook": playbook, "adapter": spec},
                        sock=sock)["run"]["run_id"]

    def wait(self, run_id, sock=None, timeout=15) -> dict:
        return cli.wait_run(sock or self.sock, run_id, timeout)

    def events(self, run_id=None) -> list[dict]:
        evs = self.req("GET", "/events?since=0&limit=1000")["events"]
        return [e for e in evs if run_id is None or e["run_id"] == run_id]


class TestSocket(DaemonCase):
    def test_permission_socket_600_dan_dir_700(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        self.assertTrue(stat.S_ISSOCK(os.stat(self.sock).st_mode))
        self.assertEqual(stat.S_IMODE(os.stat(Path(self.sock).parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.state / "events.jsonl").st_mode), 0o600)

    def test_status(self):
        s = self.req("GET", "/status")
        self.assertTrue(s["ok"])
        self.assertEqual(s["active_runs"], [])
        self.assertEqual(s["pid"], os.getpid())
        self.assertGreaterEqual(s["head_seq"], 1)

    def test_daemon_kedua_socket_sama_ditolak(self):
        with self.assertRaisesRegex(RuntimeError, "daemon lain"):
            self.make_daemon(state=self.root / "state2")

    def test_daemon_kedua_state_dir_sama_ditolak(self):
        with self.assertRaisesRegex(RuntimeError, "state dir"):
            Daemon(socket_path=self.root / "run" / "x.sock", state_dir=self.state)

    def test_socket_basi_diganti_bukan_socket_ditolak(self):
        stale = self.root / "run2" / "d.sock"
        stale.parent.mkdir(mode=0o700)
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(stale))
        s.close()                        # file socket tanpa pendengar
        d = self.make_daemon(sock=str(stale), state=self.root / "st2")
        self.assertTrue(self.req("GET", "/status", sock=str(stale))["ok"])
        d.shutdown()
        self.assertFalse(stale.exists())  # dibersihkan saat shutdown
        regular = self.root / "run2" / "file.sock"
        regular.write_text("bukan socket")
        with self.assertRaisesRegex(RuntimeError, "bukan socket"):
            self.make_daemon(sock=str(regular), state=self.root / "st3")

    def test_dir_induk_bisa_ditulis_orang_lain_ditolak(self):
        bad = self.root / "publik"
        bad.mkdir()
        os.chmod(bad, 0o777)
        with self.assertRaisesRegex(RuntimeError, "tidak bisa"):
            self.make_daemon(sock=str(bad / "d.sock"), state=self.root / "st4")


class TestRun(DaemonCase):
    def test_goal_dan_event_lengkap(self):
        rid = self.start()
        rec = self.wait(rid)
        self.assertEqual((rec["status"], rec["code"], rec["state"]), ("goal", "goal", "done"))
        self.assertEqual(rec["playbook"]["sha256"], DEMO_SHA)
        self.assertEqual([t["to"] for t in rec["transitions"]],
                         ["loading", "job_form", "submitting", "done"])
        evs = self.events(rid)
        types = [e["type"] for e in evs]
        self.assertEqual(types[0], "run_started")
        self.assertEqual(types[-1], "run_finished")
        self.assertIn("kernel", types)
        self.assertTrue(all(e["playbook_sha256"] == DEMO_SHA for e in evs))
        kernel_evs = [e["kernel"]["ev"] for e in evs if e["type"] == "kernel"]
        self.assertEqual(kernel_evs[0], "mulai")
        self.assertEqual(kernel_evs[-1], "selesai")
        self.assertEqual(kernel_evs.count("aksi"), 3)
        self.assertEqual(self.req("GET", "/status")["leases"], {})

    def test_popup_goal(self):
        rec = self.wait(self.start({"type": "sim", "scenario": "popup"}))
        self.assertEqual(rec["status"], "goal", rec["reason"])

    def test_skenario_eskalasi(self):
        cases = {"unknown": "unknown_state", "sensitive": "sensitive", "noop": "no_transition"}
        for i, (scen, code) in enumerate(cases.items()):
            with self.subTest(scen=scen):
                rec = self.wait(self.start({"type": "sim", "scenario": scen,
                                            "target": f"sim:t{i}"}))
                self.assertEqual((rec["status"], rec["code"]), ("escalate", code))
                esc = self.req("GET", "/escalations")["escalations"]
                mine = [e for e in esc if e["run_id"] == rec["run_id"]]
                self.assertEqual(len(mine), 1)
                self.assertEqual(rec["escalation_id"], mine[0]["id"])
                self.assertEqual(mine[0]["code"], code)

    def test_paket_eskalasi_sensitif(self):
        rec = self.wait(self.start({"type": "sim", "scenario": "sensitive"}))
        esc = self.req("GET", "/escalations")["escalations"][0]
        self.assertEqual(esc["state"], "session_expired")
        self.assertEqual(esc["available_actions"], [])
        self.assertEqual((esc["last_action"], esc["last_action_ok"]), ("submit", True))
        self.assertEqual(esc["last_observation"]["state"], "session_expired")
        self.assertEqual(esc["playbook"]["sha256"], DEMO_SHA)
        self.assertEqual(esc["run_id"], rec["run_id"])

    def test_list_runs(self):
        a = self.start({"type": "sim", "scenario": "happy", "target": "sim:a"})
        b = self.start({"type": "sim", "scenario": "happy", "target": "sim:b"})
        self.wait(a), self.wait(b)
        ids = [r["run_id"] for r in self.req("GET", "/runs")["runs"]]
        self.assertEqual(set(ids), {a, b})


class TestValidasi(DaemonCase):
    def test_permintaan_ditolak(self):
        sim = {"type": "sim", "scenario": "happy"}
        cases = [
            ({"playbook": "../README.md", "adapter": sim}, 400),
            ({"playbook": "/etc/passwd", "adapter": sim}, 400),
            ({"playbook": "../daemon.py", "adapter": sim}, 400),
            ({"playbook": "tidak-ada.json", "adapter": sim}, 400),
            ({"playbook": "http-job.json", "adapter": sim}, 400),     # capabilities beda
            ({"playbook": "demo.json", "adapter": {"type": "shell"}}, 400),
            ({"playbook": "demo.json", "adapter": {**sim, "argv": ["/bin/sh"]}}, 400),
            ({"playbook": "demo.json", "adapter": {**sim, "scenario": "x"}}, 400),
            ({"playbook": "demo.json", "adapter": {**sim, "target": "http:x"}}, 400),
            ({"playbook": "http-job.json",
              "adapter": {"type": "http", "base_url": "http://10.0.0.1:80"}}, 400),
            ({"playbook": "http-job.json",
              "adapter": {"type": "http", "base_url": "http://127.0.0.1:1", "actions": "x"}}, 400),
            ({"playbook": "http-job.json",
              "adapter": {"type": "cli", "state_file": "../../etc/passwd"}}, 400),
            ({"playbook": "demo.json", "adapter": sim, "extra": 1}, 400),
            ([1, 2], 400),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                status, out = self.err("POST", "/runs", body)
                self.assertEqual(status, code, out)
                self.assertFalse(out["ok"])
        self.assertEqual(self.req("GET", "/status")["leases"], {})
        self.assertEqual(self.req("GET", "/runs")["runs"], [])

    def test_http_mentah(self):
        def raw(data: bytes) -> bytes:
            s = socket.socket(socket.AF_UNIX)
            s.connect(self.sock)
            s.sendall(data)
            out = b""
            while chunk := s.recv(65536):
                out += chunk
            s.close()
            return out
        self.assertIn(b" 400 ", raw(b"POST /runs HTTP/1.0\r\nContent-Length: 5\r\n\r\n{bad}"))
        self.assertIn(b" 413 ", raw(b"POST /runs HTTP/1.0\r\nContent-Length: 999999\r\n\r\n"))
        self.assertIn(b" 404 ", raw(b"GET /tidak-ada HTTP/1.0\r\n\r\n"))
        self.assertIn(b" 404 ", raw(b"GET /runs/../../etc HTTP/1.0\r\n\r\n"))
        self.assertIn(b" 400 ", raw(b"GET /events?since=abc HTTP/1.0\r\n\r\n"))
        self.assertIn(b" 400 ", raw(b'POST /runs HTTP/1.0\r\nContent-Length: 16\r\n\r\n{"a":1,"a":2}   '))

    def test_id_tidak_dikenal(self):
        self.assertEqual(self.err("GET", "/runs/run-000000000000")[0], 404)
        self.assertEqual(self.err("POST", "/runs/run-000000000000/stop", {})[0], 404)
        self.assertEqual(self.err("POST", "/escalations/esc-000000000000/resolve",
                                  {"abort": True})[0], 404)


class TestEvents(DaemonCase):
    def test_long_poll_kembali_saat_event_datang(self):
        head = self.req("GET", "/status")["head_seq"]
        threading.Timer(0.3, self.start).start()
        t = time.monotonic()
        r = cli.get_events(self.sock, since=head, wait=5)
        dt = time.monotonic() - t
        self.assertTrue(r["events"])
        self.assertEqual(r["events"][0]["seq"], head + 1)
        self.assertEqual(r["events"][0]["type"], "run_started")
        self.assertGreater(dt, 0.25)
        self.assertLess(dt, 2.0)
        self.wait(r["events"][0]["run_id"])

    def test_long_poll_timeout_kosong(self):
        head = self.req("GET", "/status")["head_seq"]
        t = time.monotonic()
        r = cli.get_events(self.sock, since=head, wait=0.3)
        self.assertEqual((r["events"], r["next"]), ([], head))
        self.assertGreaterEqual(time.monotonic() - t, 0.28)

    def test_kursor_berurutan_tanpa_lompatan(self):
        rid = self.start()
        self.wait(rid)
        seen, since = [], 0
        while True:
            r = cli.get_events(self.sock, since=since, limit=3)
            if not r["events"]:
                break
            seen += [e["seq"] for e in r["events"]]
            since = r["next"]
        self.assertEqual(seen, list(range(1, seen[-1] + 1)))

    def test_kursor_di_depan_head(self):
        r = cli.get_events(self.sock, since=10**9, wait=5)
        self.assertTrue(r["cursor_ahead"])
        self.assertEqual(r["events"], [])

    def test_ring_buffer_terpotong_ditandai(self):
        d = self.make_daemon(sock=str(self.root / "r" / "d.sock"), state=self.root / "st-ring",
                             ring_size=5)
        s = str(d.socket_path)
        self.wait(self.start(sock=s), sock=s)
        r = cli.get_events(s, since=0)
        self.assertTrue(r["truncated"])
        self.assertEqual(len(r["events"]), 5)
        self.assertEqual(r["events"][-1]["seq"], r["head"])

    def test_jsonl_append_only_seq_lengkap(self):
        self.wait(self.start())
        lines = read_jsonl(self.state / "events.jsonl")
        self.assertEqual([e["seq"] for e in lines], list(range(1, len(lines) + 1)))
        for e in lines:
            self.assertTrue({"seq", "ts", "mono", "type", "run_id", "playbook_sha256"} <= set(e))
        self.assertEqual(lines, self.events())


class TestLease(DaemonCase):
    def slow(self, target="sim:lambat"):
        return {"type": "sim", "scenario": "happy", "target": target, "loading_s": 1.0}

    def test_satu_run_aktif_per_target(self):
        rid = self.start(self.slow())
        status, out = self.err("POST", "/runs", {"playbook": "demo.json", "adapter": self.slow()})
        self.assertEqual(status, 409)
        self.assertIn(rid, out["error"])
        other = self.start(self.slow("sim:lain"))      # target lain boleh paralel
        self.assertEqual(set(self.req("GET", "/status")["active_runs"]), {rid, other})
        self.wait(rid)
        self.wait(other)
        self.wait(self.start(self.slow()))             # setelah selesai, target bebas lagi

    def test_flock_antar_daemon(self):
        leases = self.root / "leases-bersama"
        d1 = self.make_daemon(sock=str(self.root / "a" / "d.sock"), state=self.root / "sa",
                              lease_dir=leases)
        d2 = self.make_daemon(sock=str(self.root / "b" / "d.sock"), state=self.root / "sb",
                              lease_dir=leases)
        s1, s2 = str(d1.socket_path), str(d2.socket_path)
        rid = self.start(self.slow(), sock=s1)
        status, out = self.err("POST", "/runs", {"playbook": "demo.json",
                                                 "adapter": self.slow()}, sock=s2)
        self.assertEqual(status, 409)
        self.assertIn("flock", out["error"])
        self.wait(rid, sock=s1)
        self.wait(self.start(self.slow(), sock=s2), sock=s2)

    def test_target_ditahan_eskalasi_sampai_resolve(self):
        rec = self.wait(self.start({"type": "sim", "scenario": "sensitive"}))
        status, out = self.err("POST", "/runs", {"playbook": "demo.json",
                                                 "adapter": {"type": "sim", "scenario": "happy"}})
        self.assertEqual(status, 409)
        self.assertIn(rec["escalation_id"], out["error"])
        self.req("POST", f"/escalations/{rec['escalation_id']}/resolve", {"abort": False})
        self.assertEqual(self.wait(self.start())["status"], "goal")


class TestStop(DaemonCase):
    def test_stop_run_berjalan(self):
        rid = self.start({"type": "sim", "scenario": "happy", "loading_s": 2.5})
        time.sleep(0.3)
        t = time.monotonic()
        self.req("POST", f"/runs/{rid}/stop", {})
        rec = self.wait(rid)
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual((rec["status"], rec["code"]), ("stopped", "stopped"))
        self.assertIsNone(rec["escalation_id"])
        self.assertEqual(self.req("GET", "/status")["leases"], {})
        self.assertIn("run_stop_requested", [e["type"] for e in self.events(rid)])

    def test_stop_run_selesai_409(self):
        rid = self.start()
        self.wait(rid)
        self.assertEqual(self.err("POST", f"/runs/{rid}/stop", {})[0], 409)

    def test_shutdown_menghentikan_run_dan_menghapus_socket(self):
        rid = self.start({"type": "sim", "scenario": "happy", "loading_s": 2.5})
        time.sleep(0.2)
        self.d.shutdown()
        self.assertFalse(os.path.exists(self.sock))
        lines = read_jsonl(self.state / "events.jsonl")
        fin = [e for e in lines if e["type"] == "run_finished" and e["run_id"] == rid]
        self.assertEqual(fin[0]["run"]["status"], "stopped")
        self.assertEqual(lines[-1]["type"], "daemon_stopped")


class TestEskalasi(DaemonCase):
    def esc(self, scen="sensitive", target="sim:default"):
        rec = self.wait(self.start({"type": "sim", "scenario": scen, "target": target}))
        return rec, rec["escalation_id"]

    def test_resolve_abort(self):
        rec, eid = self.esc()
        out = self.req("POST", f"/escalations/{eid}/resolve", {"abort": True, "note": "batal"})
        self.assertEqual(out["escalation"]["status"], "resolved")
        self.assertEqual(out["escalation"]["resolution"]["abort"], True)
        run = self.req("GET", f"/runs/{rec['run_id']}")["run"]
        self.assertEqual((run["status"], run["code"], run["resolution"]),
                         ("aborted", "sensitive", "aborted"))
        self.assertEqual(self.req("GET", "/escalations")["escalations"], [])
        self.assertEqual(len(self.req("GET", "/escalations?all=1")["escalations"]), 1)
        self.assertEqual(self.req("GET", "/status")["leases"], {})

    def test_resolve_ditangani(self):
        rec, eid = self.esc()
        self.req("POST", f"/escalations/{eid}/resolve", {"abort": False})
        run = self.req("GET", f"/runs/{rec['run_id']}")["run"]
        self.assertEqual((run["status"], run["resolution"]), ("escalate", "handled"))

    def test_resolve_dua_kali_dan_body_salah(self):
        _, eid = self.esc()
        for body in ({}, {"abort": "ya"}, {"abort": True, "x": 1}, {"abort": True, "note": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.err("POST", f"/escalations/{eid}/resolve", body)[0], 400)
        self.req("POST", f"/escalations/{eid}/resolve", {"abort": True})
        self.assertEqual(self.err("POST", f"/escalations/{eid}/resolve", {"abort": True})[0], 409)

    def test_event_eskalasi_di_log(self):
        rec, eid = self.esc()
        self.req("POST", f"/escalations/{eid}/resolve", {"abort": True})
        types = [e["type"] for e in self.events(rec["run_id"])]
        self.assertEqual(types[-3:], ["run_finished", "escalation_opened", "escalation_resolved"])


class TestAdapterNyata(DaemonCase):
    def test_http_fixture_goal(self):
        with FixtureProcess(faults={"loading_s": 0.05, "submitting_s": 0.05}) as fx:
            rec = self.wait(self.start({"type": "http", "base_url": fx.url,
                                        "actions": "fixture_job"}, "http-job.json"))
            self.assertEqual(rec["status"], "goal", rec["reason"])
            self.assertEqual(rec["target"], f"http:127.0.0.1:{fx.port}")
            applied = [a["target"] for a in fx.log()["actions"] if a["applied"]]
            self.assertEqual(applied, ["open_job", "details_form", "submit"])

    def test_http_fixture_login_eskalasi(self):
        with FixtureProcess(faults={"login_on_enter": "wizard_confirm"}) as fx:
            rec = self.wait(self.start({"type": "http", "base_url": fx.url}, "http-job.json"))
            self.assertEqual(rec["code"], "sensitive")
            self.assertNotIn("submit", [a["target"] for a in fx.log()["actions"]])

    def test_cli_fixture_goal(self):
        (self.root / "cli").mkdir(exist_ok=True)
        fixture_cli.init_state(self.root / "cli" / "job.json")
        rec = self.wait(self.start({"type": "cli", "profile": "fixture_job",
                                    "state_file": "job.json"}, "http-job.json"))
        self.assertEqual(rec["status"], "goal", rec["reason"])
        self.assertTrue(rec["target"].startswith("cli:fixture_job:"))


CHROME_OK = os.access(browser_adapter.DEFAULT_CHROME, os.X_OK)


@unittest.skipUnless(CHROME_OK, "Chromium lokal tidak tersedia")
class TestBrowserDaemon(DaemonCase):
    """Adapter browser lewat daemon: Chromium nyata terhadap fixture_web loopback."""

    @classmethod
    def setUpClass(cls):
        cls.fx = FixtureWebProcess().start()

    @classmethod
    def tearDownClass(cls):
        cls.fx.stop()
        leftover = browser_adapter.processes_mentioning(f"{os.sep}le-browser-")
        assert not leftover, f"proses Chromium tertinggal: {leftover}"

    def setUp(self):
        super().setUp()
        self.fx.reset()

    def spec(self, url, **kw):
        return {"type": "browser", "profile": "fixture_web", "base_url": url, **kw}

    def test_goal_lewat_cli_browser(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["--socket", self.sock, "run", "browser-job.json",
                           "--browser", self.fx.variant_url(), "--wait"])
        rec = json.loads(out.getvalue())["run"]
        self.assertEqual(rc, 0, rec["reason"])
        self.assertEqual(rec["target"], f"browser:fixture_web:127.0.0.1:{self.fx.port}")
        self.assertEqual(self.fx.pages(), ["home", "form", "loading", "review", "done"])
        types = [e["type"] for e in self.events(rec["run_id"])]
        self.assertLess(types.index("adapter_started"), types.index("run_finished"))
        self.assertEqual(self.req("GET", "/status")["leases"], {})

    def test_login_sensitif_tanpa_submit_target_ditahan(self):
        url = self.fx.variant_url("login")
        rec = self.wait(self.start(self.spec(url), "browser-job.json"), timeout=30)
        self.assertEqual((rec["status"], rec["code"], rec["state"]),
                         ("escalate", "sensitive", "login_required"))
        time.sleep(0.2)
        clicks = [e.get("id") for e in self.fx.events("click")]
        self.assertEqual(clicks, ["start", "next"])           # confirm/login tidak pernah diklik
        self.assertNotIn("done", self.fx.pages())
        esc = self.req("GET", "/escalations")["escalations"][0]
        self.assertEqual((esc["code"], esc["available_actions"]), ("sensitive", []))
        self.assertTrue(esc["last_observation"]["facts"]["signals"]["login"])
        st, _ = self.err("POST", "/runs", {"playbook": "browser-job.json",
                                           "adapter": self.spec(self.fx.variant_url())})
        self.assertEqual(st, 409)                             # target (origin) ditahan eskalasi
        self.req("POST", f"/escalations/{esc['id']}/resolve", {"abort": True, "note": "uji"})
        self.assertEqual(self.req("GET", "/status")["leases"], {})

    def test_validasi_kunci_dan_url_ketat_tanpa_spawn(self):
        base = self.fx.variant_url()
        port = self.fx.port
        bad = [
            self.spec(base, extra=1),
            self.spec(base, state_rules=[]),
            self.spec(base, actions={"x": {"kind": "click", "selector": "#a"}}),
            {"type": "browser", "base_url": base},                       # profil wajib
            self.spec(base, profile="bebas"),
            self.spec(f"http://localhost:{port}/"),                      # wajib IP literal
            self.spec(f"http://192.0.2.1:{port}/"),
            self.spec(f"https://127.0.0.1:{port}/"),
            self.spec(f"http://127.0.0.1/"),                             # port eksplisit
            self.spec(f"http://127.0.0.1:{port}/?a=1"),
            self.spec(f"http://u:p@127.0.0.1:{port}/"),
            self.spec(f"http://127.0.0.1:{port}/lain/"),
            self.spec(f"http://127.0.0.1:{port}/v/../etc/"),
            self.spec(base, timeout_s=5),
            self.spec(base, timeout_s=True),
        ]
        for spec in bad:
            st, body = self.err("POST", "/runs", {"playbook": "browser-job.json", "adapter": spec})
            self.assertEqual(st, 400, (spec, body))
        self.assertEqual(self.req("GET", "/status")["leases"], {})
        self.assertEqual(browser_adapter.processes_mentioning(f"{os.sep}le-browser-"), [])


class _SlowStartAdapter:
    """Adapter palsu: start() menahan sampai close() dipanggil (meniru Chromium lambat)."""

    def __init__(self):
        self.released = threading.Event()
        self.closed_from = []

    def capabilities(self):
        return frozenset(demo.ACTIONS)

    def start(self):
        self.released.wait(30)

    def observe(self):
        raise RuntimeError("tidak dipakai")

    def act(self, action):
        raise RuntimeError("tidak dipakai")

    def close(self):
        self.closed_from.append(threading.current_thread().name)
        self.released.set()


class TestShutdownAdapterBerat(DaemonCase):
    def test_shutdown_menutup_adapter_yang_masih_start(self):
        box = {}

        def factory(spec, d):
            box["a"] = _SlowStartAdapter()
            return box["a"], "slow:x", dict(spec)
        d = self.make_daemon(sock=str(self.root / "run2" / "d.sock"), state=self.root / "st2",
                             adapter_factories={"slow": factory})
        self.req("POST", "/runs", {"playbook": "demo.json", "adapter": {"type": "slow"}},
                 sock=str(d.socket_path))
        time.sleep(0.2)
        t0 = time.monotonic()
        d.shutdown(timeout=0.5)
        self.assertLess(time.monotonic() - t0, 4)
        # close() dipanggil dari thread shutdown (bukan menunggu start 30 s selesai sendiri).
        self.assertIn(threading.current_thread().name, box["a"].closed_from)
        self.assertEqual(d.status()["active_runs"], [])


def _spawn_daemon(sock: str, state: Path) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, str(HERE / "daemon.py"), "--socket", sock,
                          "--state-dir", str(state)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    ready, _, _ = select.select([p.stdout], [], [], 10)
    line = p.stdout.readline().decode() if ready else ""
    if not line.startswith("READY"):
        p.kill()
        raise RuntimeError(f"daemon gagal start: {line!r} {p.stderr.read()[-500:]!r}")
    return p


class TestRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sock = str(self.root / "run" / "d.sock")
        self.state = self.root / "state"

    def _kill(self, p):
        if p.poll() is None:
            p.kill()
        p.wait(5)
        p.stdout.close()
        p.stderr.close()

    def test_sigkill_run_ditandai_aborted_tidak_resume(self):
        p = _spawn_daemon(self.sock, self.state)
        self.addCleanup(self._kill, p)
        rid = cli.request(self.sock, "POST", "/runs", {
            "playbook": "demo.json",
            "adapter": {"type": "sim", "scenario": "happy", "loading_s": 2.5}})["run"]["run_id"]
        time.sleep(0.3)
        os.kill(p.pid, signal.SIGKILL)
        p.wait(5)
        log = self.state / "events.jsonl"
        before = log.read_bytes()
        old_head = read_jsonl(log)[-1]["seq"]
        with open(log, "ab") as f:
            f.write(b'{"seq": 99999, "type": "terpot')     # baris terakhir terpotong (crash)

        p2 = _spawn_daemon(self.sock, self.state)
        self.addCleanup(self._kill, p2)
        run = cli.request(self.sock, "GET", f"/runs/{rid}")["run"]
        self.assertEqual((run["status"], run["code"]), ("aborted", "daemon_restart"))
        self.assertIn(run["state"], ("loading", "home"))
        escs = cli.request(self.sock, "GET", "/escalations")["escalations"]
        self.assertEqual([(e["run_id"], e["code"]) for e in escs], [(rid, "daemon_restart")])
        st = cli.request(self.sock, "GET", "/status")
        self.assertEqual(st["recovered"]["aborted_runs"], [rid])
        self.assertEqual(st["leases"], {"sim:default": f"esc:{escs[0]['id']}"})
        with self.assertRaises(cli.DaemonError) as cm:   # target ditahan sampai resolve
            cli.request(self.sock, "POST", "/runs", {"playbook": "demo.json",
                                                     "adapter": {"type": "sim"}})
        self.assertEqual(cm.exception.status, 409)

        time.sleep(2.7)   # lebih lama dari sisa run lama: tidak ada event kernel baru
        lines = read_jsonl_tolerant(log)
        after_restart = [e for e in lines if e["seq"] > old_head]
        self.assertEqual(after_restart[0]["seq"], old_head + 1)
        self.assertFalse([e for e in after_restart
                          if e["run_id"] == rid and e["type"] == "kernel"])
        types = [e["type"] for e in after_restart]
        self.assertEqual(types[:4], ["log_corrupt_lines", "run_aborted", "escalation_opened",
                                     "daemon_started"])
        self.assertTrue(log.read_bytes().startswith(before))   # append-only
        seqs = [e["seq"] for e in lines]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))

        eid = escs[0]["id"]
        cli.request(self.sock, "POST", f"/escalations/{eid}/resolve", {"abort": True})
        self.assertEqual(cli.request(self.sock, "GET", "/status")["leases"], {})

    @unittest.skipUnless(CHROME_OK, "Chromium lokal tidak tersedia")
    def test_sigkill_saat_run_browser_chromium_keluar_dan_profil_disapu(self):
        fx = FixtureWebProcess().start()
        self.addCleanup(fx.stop)
        p = _spawn_daemon(self.sock, self.state)
        self.addCleanup(self._kill, p)
        cli.request(self.sock, "POST", "/runs", {
            "playbook": "browser-job.json",
            "adapter": {"type": "browser", "profile": "fixture_web",
                        "base_url": fx.variant_url("slowload")}})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            evs = cli.request(self.sock, "GET", "/events?since=0&limit=1000")["events"]
            if any(e["type"] == "adapter_started" for e in evs):
                break
            time.sleep(0.05)
        mine = []
        for d in Path(tempfile.gettempdir()).glob("le-browser-*"):
            try:
                if json.loads((d / "owner.json").read_text())["pid"] == p.pid:
                    mine.append(str(d))
            except (OSError, ValueError, KeyError):
                pass
        self.assertEqual(len(mine), 1, "profil Chromium milik daemon tidak ditemukan")
        self.assertTrue(browser_adapter.processes_mentioning(mine[0]))
        os.kill(p.pid, signal.SIGKILL)
        p.wait(5)
        deadline = time.monotonic() + 5
        while browser_adapter.processes_mentioning(mine[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(browser_adapter.processes_mentioning(mine[0]), [],
                         "Chromium yatim tetap hidup setelah daemon SIGKILL")
        self.assertTrue(os.path.isdir(mine[0]))
        p2 = _spawn_daemon(self.sock, self.state)
        self.addCleanup(self._kill, p2)
        self.assertFalse(os.path.exists(mine[0]), "profil yatim tidak disapu saat restart")
        evs = cli.request(self.sock, "GET", "/events?since=0&limit=1000")["events"]
        swept = [e for e in evs if e["type"] == "browser_profiles_swept"]
        self.assertEqual(len(swept), 1)
        self.assertIn(mine[0], swept[0]["paths"])
        st = cli.request(self.sock, "GET", "/status")
        self.assertEqual(len(st["recovered"]["aborted_runs"]), 1)

    def test_sigterm_bersih_dan_restart_tanpa_abort(self):
        p = _spawn_daemon(self.sock, self.state)
        rid = cli.request(self.sock, "POST", "/runs", {
            "playbook": "demo.json", "adapter": {"type": "sim"}})["run"]["run_id"]
        cli.wait_run(self.sock, rid)
        p.terminate()
        self.assertEqual(p.wait(10), 0)
        p.stdout.close()
        p.stderr.close()
        self.assertFalse(os.path.exists(self.sock))
        p2 = _spawn_daemon(self.sock, self.state)
        self.addCleanup(self._kill, p2)
        st = cli.request(self.sock, "GET", "/status")
        self.assertEqual(st["recovered"]["aborted_runs"], [])
        self.assertEqual(cli.request(self.sock, "GET", f"/runs/{rid}")["run"]["status"], "goal")


def read_jsonl_tolerant(path: Path) -> list[dict]:
    out = []
    for x in path.read_text().splitlines():
        try:
            out.append(json.loads(x))
        except ValueError:
            pass
    return out


class TestCliTool(DaemonCase):
    def cli(self, *args, sock=None):
        p = subprocess.run([sys.executable, str(HERE / "cli.py"), "--socket", sock or self.sock,
                            "--compact", *args], capture_output=True, timeout=30)
        out = p.stdout.decode().strip()
        return p.returncode, json.loads(out) if out else None

    def test_alur_lengkap(self):
        rc, st = self.cli("status")
        self.assertEqual((rc, st["ok"]), (0, True))
        rc, out = self.cli("run", "demo.json", "--sim", "happy", "--wait")
        self.assertEqual((rc, out["run"]["status"]), (0, "goal"))
        rc, out = self.cli("run", "demo.json", "--sim", "sensitive", "--target", "sim:s", "--wait")
        self.assertEqual((rc, out["run"]["code"]), (3, "sensitive"))
        rc, out = self.cli("escalations")
        self.assertEqual((rc, len(out["escalations"])), (0, 1))
        eid = out["escalations"][0]["id"]
        rc, out = self.cli("resolve", eid, "--abort", "--note", "uji")
        self.assertEqual((rc, out["escalation"]["status"]), (0, "resolved"))
        rc, out = self.cli("events", "--since", "0", "--limit", "5")
        self.assertEqual((rc, [e["seq"] for e in out["events"]]), (0, [1, 2, 3, 4, 5]))
        rc, out = self.cli("runs")
        self.assertEqual(len(out["runs"]), 2)

    def test_run_lalu_stop(self):
        rc, out = self.cli("run", "demo.json", "--sim", "happy", "--loading-s", "2.5")
        self.assertEqual(rc, 0)
        rid = out["run"]["run_id"]
        rc, _ = self.cli("stop", rid)
        self.assertEqual(rc, 0)
        self.assertEqual(self.wait(rid)["status"], "stopped")
        rc, out = self.cli("runs", rid)
        self.assertEqual(out["run"]["status"], "stopped")

    def test_kode_keluar_error(self):
        rc, out = self.cli("stop", "run-000000000000")
        self.assertEqual((rc, out["status"]), (1, 404))
        rc, _ = self.cli("status", sock=str(self.root / "tidak-ada.sock"))
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
