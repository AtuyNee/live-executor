"""Test integrasi BrowserAdapter dengan Chromium headless NYATA + fixture_web loopback.

Setiap test memakai proses Chromium sendiri (profil sementara baru) dan
memverifikasi bahwa proses + direktori profil sudah hilang setelah close().
Efek nyata diverifikasi dari sisi server fixture: halaman yang diminta dan
event klik/input yang dilaporkan halaman (bukan dari klaim adapter).

Butuh Chromium lokal (BROWSER_TEST_CHROME, LIVE_EXECUTOR_CHROME, atau di PATH).
Tanpa Chromium,
test dilewati dengan alasan jelas — bukan dianggap lulus diam-diam.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

import browser_adapter as ba
from browser_adapter import BrowserAdapter, BrowserStartError, check_url, origin_of
from fixture_web import (DOWNLOAD_MARKER, EDITABLE_SECRET, FIXTURE_WEB_ACTIONS,
                         FIXTURE_WEB_STATE_RULES, FixtureWebProcess)
from kernel import Action, Executor, RealClock
from playbook import load_playbook

HERE = Path(__file__).resolve().parent
CHROME = os.environ.get("BROWSER_TEST_CHROME", ba.DEFAULT_CHROME)
HAVE_CHROME = os.path.isfile(CHROME) and os.access(CHROME, os.X_OK)
PB = load_playbook(HERE / "playbooks" / "browser-job.json")
FX: FixtureWebProcess | None = None


def setUpModule():
    global FX
    if HAVE_CHROME:
        FX = FixtureWebProcess().start()


def tearDownModule():
    if FX is not None:
        FX.stop()
    # Tidak boleh ada proses Chromium milik test yang tertinggal.
    leftover = ba.processes_mentioning(f"{os.sep}le-browser-")
    assert not leftover, f"proses Chromium tertinggal: {leftover}"


@unittest.skipUnless(HAVE_CHROME, f"Chromium tidak tersedia di {CHROME}")
class BrowserCase(unittest.TestCase):
    def setUp(self):
        FX.reset()

    def adapter(self, *variants, path="", **kw) -> BrowserAdapter:
        kw.setdefault("state_rules", FIXTURE_WEB_STATE_RULES)
        kw.setdefault("actions", FIXTURE_WEB_ACTIONS)
        kw.setdefault("chrome_path", CHROME)
        a = BrowserAdapter(FX.variant_url(*variants) + path, **kw)
        self.addCleanup(self.assert_cleaned, a)
        self.addCleanup(a.close)
        return a

    def assert_cleaned(self, a: BrowserAdapter):
        tmp = a.chromium.tmpdir
        self.assertTrue(tmp and not os.path.exists(tmp), "profil sementara tidak dihapus")
        self.assertEqual(ba.processes_mentioning(tmp), [], "proses Chromium tertinggal")

    def run_pb(self, *variants):
        a = self.adapter(*variants)
        return Executor(a, PB, clock=RealClock()).run(), a

    def wait_state(self, a: BrowserAdapter, state: str, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = a.observe()
            if last.state == state:
                return last
            time.sleep(0.03)
        self.fail(f"state {state!r} tidak tercapai; terakhir {last.state!r} {last.detail!r} "
                  f"{dict(last.facts).get('error')}")

    def open(self, a: BrowserAdapter, state: str = "home"):
        self.wait_state(a, "blank")
        self.assertTrue(a.act(Action("open_home", "blank")).ok)
        return self.wait_state(a, state)

    def clicks(self) -> list:
        time.sleep(0.15)   # laporan halaman (fetch keepalive) asinkron
        return [e.get("id") for e in FX.events("click")]

    def inputs(self) -> list:
        time.sleep(0.15)
        return FX.events("input")


# --------------------------------------------------------------------------
# Kernel + playbook browser-job.json lewat Chromium nyata

class TestAlurKernel(BrowserCase):
    def test_goal_multi_langkah(self):
        res, _ = self.run_pb()
        self.assertEqual(res.status, "goal", res.reason)
        self.assertEqual([(t.from_state, t.to_state) for t in res.transitions],
                         [("blank", "home"), ("home", "form_empty"), ("form_empty", "form_filled"),
                          ("form_filled", "loading"), ("loading", "review"), ("review", "done")])
        self.assertEqual(FX.pages(), ["home", "form", "loading", "review", "done"])
        self.assertEqual(self.clicks(), ["start", "next", "confirm"])
        self.assertEqual([e["len"] for e in self.inputs()], [len("Pengguna Uji")])

    def test_popup_dom_ditangani_playbook(self):
        res, _ = self.run_pb("popup")
        self.assertEqual(res.status, "goal", res.reason)
        t = [x for x in res.transitions if x.from_state == "home"][0]
        self.assertEqual(t.via, ("popup_notice",))
        self.assertEqual(self.clicks(), ["start", "notice-close", "next", "confirm"])

    def test_dialog_js_ditangani_playbook(self):
        res, _ = self.run_pb("jsalert")
        self.assertEqual(res.status, "goal", res.reason)
        self.assertIn(("loading", "review", ("js_dialog",)),
                      [(t.from_state, t.to_state, t.via) for t in res.transitions])
        self.assertIn("dismiss_dialog", [a for t in res.transitions for a in t.actions])

    def _sensitive(self, variant, state):
        res, _ = self.run_pb(variant)
        self.assertEqual((res.status, res.code, res.state), ("escalate", "sensitive", state),
                         res.reason)
        self.assertEqual(res.available_actions, ())
        self.assertEqual(res.last_action, "click_next")      # tidak ada aksi sesudah sensitif
        self.assertNotIn("done", FX.pages())
        self.assertEqual(self.clicks(), ["start", "next"])   # confirm/login tidak pernah diklik
        return res

    def test_login_sensitif_tanpa_aksi_dan_tanpa_nilai_input(self):
        res = self._sensitive("login", "login_required")
        facts = dict(res.last_observation.facts)
        pw = [e for e in facts["elements"] if e.get("selector") == "#pw"][0]
        self.assertTrue(pw["sensitive"])
        self.assertTrue(all("value" not in e for e in facts["elements"]))
        self.assertTrue(facts["signals"]["login"])

    def test_payment_sensitif(self):
        self._sensitive("payment", "payment_required")

    def test_captcha_sensitif(self):
        self._sensitive("captcha", "captcha_required")

    def test_elemen_hilang_ditolak_tanpa_efek(self):
        res, _ = self.run_pb("missing")
        self.assertEqual(res.code, "act_failed")
        self.assertIn("element_missing", res.reason)
        self.assertEqual(FX.pages(), ["home", "form"])
        self.assertEqual(self.clicks(), ["start"])

    def test_elemen_ambigu_ditolak_tanpa_efek(self):
        res, _ = self.run_pb("ambiguous")
        self.assertEqual(res.code, "act_failed")
        self.assertIn("element_ambiguous", res.reason)
        self.assertEqual(self.clicks(), ["start"])

    def test_elemen_tertutup_lapisan_ditolak(self):
        res, _ = self.run_pb("covered")
        self.assertEqual(res.code, "act_failed")
        self.assertIn("element_covered", res.reason)
        self.assertEqual(self.clicks(), [])

    def test_state_ambigu_jadi_unknown(self):
        res, _ = self.run_pb("ambistate")
        self.assertEqual(res.code, "unknown_state")
        self.assertEqual(dict(res.last_observation.facts)["error"], "ambiguous")
        self.assertNotIn("confirm", self.clicks())

    def test_halaman_hang_unknown_navigating(self):
        t = time.monotonic()
        res, _ = self.run_pb("hang")
        self.assertEqual(res.code, "unknown_state", res.reason)
        self.assertEqual(dict(res.last_observation.facts)["error"], "navigating")
        self.assertLess(time.monotonic() - t, 6)
        self.assertNotIn("done", FX.pages())

    def test_renderer_macet_unknown_timeout_dan_close_cepat(self):
        res, a = self.run_pb("busy")
        self.assertEqual(res.code, "unknown_state", res.reason)
        self.assertEqual(dict(res.last_observation.facts)["error"], "timeout")
        t = time.monotonic()
        a.close()
        self.assertLess(time.monotonic() - t, 5)

    def test_navigasi_gagal_unknown(self):
        res, _ = self.run_pb("navfail")
        self.assertEqual(res.code, "unknown_state")
        self.assertEqual(dict(res.last_observation.facts)["error"], "navigation_error")

    def test_pindah_ke_origin_luar_unknown_tanpa_trafik_luar(self):
        res, _ = self.run_pb("offsite")
        self.assertEqual(res.code, "unknown_state")
        self.assertIn(dict(res.last_observation.facts)["error"],
                      ("navigation_error", "origin_not_allowed"))
        self.assertEqual(FX.pages(), ["home", "form"])


# --------------------------------------------------------------------------
# Race dan popup saat act (level adapter, deterministik)

class TestRace(BrowserCase):
    def test_state_berubah_antara_observe_dan_act_ditolak(self):
        a = self.adapter("race")
        self.open(a)
        self.assertTrue(a.act(Action("start_job", "home")).ok)
        self.wait_state(a, "form_empty")             # keputusan kernel dibuat di sini
        time.sleep(0.8)                              # halaman berganti (0,6 s) sebelum act
        r = a.act(Action("type_name", "form_empty"))
        self.assertFalse(r.ok)
        self.assertIn("ditolak tanpa efek", r.detail)
        self.assertEqual(self.inputs(), [])

    def test_popup_muncul_sebelum_act_tidak_ada_klik_buta(self):
        a = self.adapter("popup_late")
        self.open(a)
        self.assertTrue(a.act(Action("start_job", "home")).ok)
        self.wait_state(a, "form_empty")
        time.sleep(0.9)                              # popup muncul 0,7 s setelah form
        r = a.act(Action("type_name", "form_empty"))
        self.assertFalse(r.ok)
        self.assertIn("state_changed", r.detail)
        self.assertIn("popup_notice", r.detail)
        # Bahkan dengan rule_state yang benar, elemen di luar dialog tidak boleh disentuh.
        for name in ("type_name", "click_next"):
            r = a.act(Action(name, "popup_notice"))
            self.assertFalse(r.ok)
            self.assertIn("dialog_blocks", r.detail)
        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.clicks(), ["start"])
        self.assertTrue(a.act(Action("dismiss_popup", "popup_notice")).ok)
        self.wait_state(a, "form_empty")

    def test_dialog_js_terbuka_aksi_dom_ditolak(self):
        a = self.adapter("jsalert", path="review")
        self.wait_state(a, "blank")
        a.act(Action("open_home", "blank"))     # base_url = review; alert() saat dimuat
        o = self.wait_state(a, "js_dialog")
        self.assertEqual(dict(o.facts)["dialog"]["type"], "alert")
        r = a.act(Action("confirm", "review"))
        self.assertFalse(r.ok)
        self.assertIn("dialog JS", r.detail)
        self.assertFalse(a.act(Action("dismiss_dialog", "review")).ok)   # rule_state salah
        self.assertTrue(a.act(Action("dismiss_dialog", "js_dialog")).ok)
        self.wait_state(a, "review")
        self.assertEqual(self.clicks(), [])


# --------------------------------------------------------------------------
# Allowlist aksi/navigasi, field sensitif, facts

class TestAllowlist(BrowserCase):
    def test_aksi_di_luar_allowlist_ditolak_tanpa_cdp(self):
        a = self.adapter(allowed_actions={"open_home", "start_job"})
        self.open(a)
        calls = a._cdp.calls
        for name in ("confirm", "hapus_semua"):
            r = a.act(Action(name, "home"))
            self.assertFalse(r.ok)
            self.assertIn("di luar allowlist", r.detail)
        self.assertEqual(a._cdp.calls, calls)
        self.assertEqual(self.clicks(), [])

    def test_navigasi_di_luar_allowlist_ditolak_saat_konstruksi(self):
        base = FX.variant_url()
        bad = ["http://192.0.2.1/", "javascript:alert(1)", "file:///etc/hostname",
               f"http://user:rahasia@127.0.0.1:{FX.port}/", "data:text/html,hai",
               f"http://127.0.0.1:{FX.port + 1 if FX.port < 65535 else 1}/",
               "chrome://settings", " http://127.0.0.1/"]
        for url in bad:
            with self.assertRaises(ValueError, msg=url):
                BrowserAdapter(base, state_rules=FIXTURE_WEB_STATE_RULES,
                               actions={"go": {"kind": "navigate", "url": url}},
                               chrome_path=CHROME)
        self.assertEqual(ba.processes_mentioning(f"{os.sep}le-browser-"), [])

    def test_konfigurasi_tidak_aman_ditolak(self):
        rules, acts = FIXTURE_WEB_STATE_RULES, FIXTURE_WEB_ACTIONS
        cases = [
            dict(base_url="http://192.0.2.1:80/"),                       # bukan loopback
            dict(allow_remote=True, no_sandbox=True,
                 allowed_origins=["https://contoh.invalid"]),            # tanpa sandbox + remote
            dict(state_rules=[{"state": "x", "selectr": "#a"}]),         # kunci asing
            dict(state_rules=[{"state": "unknown", "selector": "#a"}]),  # label cadangan
            dict(actions={"a": {"kind": "eval", "js": "1"}}),            # kind tak dikenal
            dict(actions={"a": {"kind": "type", "selector": "#n", "text": "a\nb"}}),
            dict(actions={"a": {"kind": "click", "selector": "#n", "x": 1}}),
            dict(actions={"a": {"kind": "dialog", "accept": True}}),       # "ya" buta
        ]
        for kw in cases:
            base = kw.pop("base_url", FX.variant_url())
            kw.setdefault("state_rules", rules)
            kw.setdefault("actions", acts)
            with self.assertRaises(ValueError, msg=str(kw)):
                BrowserAdapter(base, chrome_path=CHROME, **kw)

    def test_ketik_ke_field_sensitif_ditolak(self):
        acts = {**FIXTURE_WEB_ACTIONS,
                "type_email": {"kind": "type", "selector": "#email", "text": "contoh"}}
        a = self.adapter("emailfield", actions=acts)
        self.open(a)
        self.assertTrue(a.act(Action("start_job", "home")).ok)
        o = self.wait_state(a, "form_empty")
        em = [e for e in dict(o.facts)["elements"] if e.get("selector") == "#email"][0]
        self.assertTrue(em["sensitive"])
        r = a.act(Action("type_email", "form_empty"))
        self.assertFalse(r.ok)
        self.assertIn("sensitive_field", r.detail)
        self.assertEqual(self.inputs(), [])

    def test_facts_tanpa_nilai_input(self):
        a = self.adapter()
        self.open(a)
        self.assertTrue(a.act(Action("start_job", "home")).ok)
        self.wait_state(a, "form_empty")
        self.assertTrue(a.act(Action("type_name", "form_empty")).ok)
        o = self.wait_state(a, "form_filled")
        self.assertNotIn("Pengguna Uji", repr(dict(o.facts)))
        self.assertTrue(all("value" not in e for e in dict(o.facts)["elements"]))
        self.assertEqual(dict(o.facts)["url"], f"{FX.url}/form")

    def test_check_url_unit(self):
        allowed = ["http://127.0.0.1:8000"]
        self.assertEqual(check_url("http://127.0.0.1:8000/a?b=1", allowed),
                         "http://127.0.0.1:8000/a?b=1")
        for u in ("https://127.0.0.1:8000/", "http://127.0.0.1:8001/", "ftp://127.0.0.1:8000/",
                  "http://a@127.0.0.1:8000/", "http://127.0.0.1:8000/\x00", "http://127.0.0.1:99999/"):
            with self.assertRaises(ValueError, msg=u):
                check_url(u, allowed)
        self.assertEqual(origin_of("http://127.0.0.1:80/x"), "http://127.0.0.1")
        self.assertEqual(origin_of("http://[::1]:9/x"), "http://[::1]:9")


# --------------------------------------------------------------------------
# Kontrak waktu/seq, crash, close

class TestKontrak(BrowserCase):
    def test_seq_monoton_captured_at_konservatif_sent_at_jujur(self):
        a = self.adapter()
        clock = a.clock
        prev_seq, prev_cap = 0, float("-inf")
        for i in range(6):
            before = clock.now()
            o = a.observe()
            after = clock.now()
            self.assertEqual(o.seq, prev_seq + 1)
            self.assertGreaterEqual(o.captured_at, prev_cap)
            self.assertLessEqual(before, o.captured_at)
            self.assertLessEqual(o.captured_at, after)
            prev_seq, prev_cap = o.seq, o.captured_at
            if i == 1:
                before = clock.now()
                r = a.act(Action("open_home", "blank"))
                after = clock.now()
                self.assertTrue(r.ok)
                self.assertLessEqual(before, r.sent_at)
                self.assertLessEqual(r.sent_at, after)
                sent = r.sent_at
            if i == 2:
                self.assertGreaterEqual(o.captured_at, sent)  # observe sesudah act = bukti kausal
        a.close()
        o = a.observe()                                       # gagal pun menaikkan seq
        self.assertEqual((o.state, o.seq, dict(o.facts)["error"]), ("unknown", prev_seq + 1, "closed"))
        self.assertGreaterEqual(o.captured_at, prev_cap)
        self.assertFalse(a.act(Action("start_job", "home")).ok)

    def test_browser_dibunuh_dari_luar(self):
        a = self.adapter()
        self.open(a)
        os.killpg(a.chromium.proc.pid, signal.SIGKILL)
        a.chromium.proc.wait(5)
        o = a.observe()
        self.assertEqual(o.state, "unknown")
        self.assertIn(dict(o.facts)["error"], ("browser_exited", "connection"))
        r = a.act(Action("start_job", "home"))
        self.assertFalse(r.ok)
        res = Executor(a, PB, clock=RealClock()).run()
        self.assertEqual(res.status, "escalate")
        self.assertEqual(self.clicks(), [])

    def test_renderer_crash(self):
        a = self.adapter()
        self.open(a)
        try:
            a._test_cdp("Page.crash", timeout=1.0)
        except Exception:      # balasan Page.crash memang tidak pernah datang
            pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            o = a.observe()
            if o.state == "unknown":
                break
            time.sleep(0.05)
        self.assertEqual(dict(o.facts)["error"], "target_crashed")
        self.assertFalse(a.act(Action("start_job", "home")).ok)

    def test_close_idempoten_dan_dari_thread_lain_saat_macet(self):
        a = self.adapter("busy", path="review", timeout_s=5.0)
        self.wait_state(a, "blank")
        a.act(Action("open_home", "blank"))     # review dengan skrip yang berputar terus
        time.sleep(0.5)
        box = {}

        def obs():
            box["o"] = a.observe()
        th = threading.Thread(target=obs)
        t = time.monotonic()
        th.start()
        time.sleep(0.3)
        a.close()
        a.close()
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertLess(time.monotonic() - t, 4)       # tidak menunggu timeout_s 5 s penuh
        self.assertEqual(box["o"].state, "unknown")
        a.close()

    def test_start_gagal_dibersihkan(self):
        with self.assertRaises(BrowserStartError):
            BrowserAdapter(FX.variant_url(), state_rules=FIXTURE_WEB_STATE_RULES,
                           actions=FIXTURE_WEB_ACTIONS, chrome_path="/bin/false")
        with self.assertRaises(BrowserStartError):
            BrowserAdapter(FX.variant_url(), state_rules=FIXTURE_WEB_STATE_RULES,
                           actions=FIXTURE_WEB_ACTIONS, chrome_path="/tidak/ada/chrome")

    def test_belum_start(self):
        a = self.adapter(autostart=False)
        o = a.observe()
        self.assertEqual(dict(o.facts)["error"], "not_started")
        self.assertFalse(a.act(Action("open_home", "blank")).ok)
        a.start()
        self.wait_state(a, "blank")


# --------------------------------------------------------------------------
# Sinyal sensitif yang tersembunyi dari querySelectorAll dokumen utama,
# frame yang tidak bisa diperiksa, dan nilai field di facts (regresi review)

class TestSensitifTersembunyi(BrowserCase):
    def _sensitive(self, variant, state):
        res, _ = self.run_pb(variant)
        self.assertEqual((res.status, res.code, res.state), ("escalate", "sensitive", state),
                         res.reason)
        self.assertEqual(res.last_action, "click_next")
        self.assertNotIn("done", FX.pages())
        self.assertEqual(self.clicks(), ["start", "next"])   # confirm tidak pernah diklik
        return res

    def test_login_di_iframe_same_origin(self):
        res = self._sensitive("iframe_login", "login_required")
        self.assertGreaterEqual(dict(res.last_observation.facts)["signals"]["frames"], 1)

    def test_login_di_open_shadow_root(self):
        res = self._sensitive("shadow_login", "login_required")
        self.assertGreaterEqual(dict(res.last_observation.facts)["signals"]["shadow_roots"], 1)

    def test_field_password_kustom_text_security(self):
        self._sensitive("textsec_login", "login_required")

    def test_iframe_buram_unknown_tanpa_aksi(self):
        res, _ = self.run_pb("xframe")
        self.assertEqual(res.code, "unknown_state", res.reason)
        facts = dict(res.last_observation.facts)
        self.assertEqual(facts["error"], "opaque_frame")
        self.assertEqual(facts["signals"]["opaque_frames"], 1)
        self.assertEqual(self.clicks(), ["start", "next"])
        self.assertNotIn("done", FX.pages())

    def test_contenteditable_dan_role_textbox_tidak_bocor_ke_facts(self):
        a = self.adapter("editable")
        self.open(a)
        self.assertTrue(a.act(Action("start_job", "home")).ok)
        o = self.wait_state(a, "form_empty")
        dump = json.dumps(dict(o.facts), ensure_ascii=False)
        self.assertNotIn(EDITABLE_SECRET, dump)
        types = {e.get("type") for e in dict(o.facts)["elements"]}
        self.assertIn("contenteditable", types)     # elemennya tetap dilaporkan, isinya tidak
        self.assertIn("textbox", types)


# --------------------------------------------------------------------------
# Isolasi proses: pipa DevTools tanpa port, uid khusus + sandbox, LNA, unduhan,
# browser yatim saat induk mati

def _listening_inodes() -> set[str]:
    out = set()
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(f).read_text().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            parts = ln.split()
            if len(parts) > 9 and parts[3] == "0A":
                out.add(parts[9])
    return out


def _socket_inodes(pids) -> set[str]:
    out = set()
    for pid in pids:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:["):
                    out.add(link[8:-1])
        except OSError:
            continue
    return out


def _status(pid) -> dict:
    return {k: v.strip() for k, _, v in
            (x.partition(":") for x in Path(f"/proc/{pid}/status").read_text().splitlines())}


class TestIsolasiProses(BrowserCase):
    def test_tanpa_port_tcp_devtools(self):
        # Kontrol positif: helper memang mendeteksi socket LISTEN milik suatu proses.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        probe.listen(1)
        self.addCleanup(probe.close)
        self.assertTrue(_socket_inodes([os.getpid()]) & _listening_inodes())
        a = self.adapter()
        self.open(a)
        pids = ba.processes_mentioning(a.chromium.tmpdir)
        self.assertTrue(pids)
        self.assertEqual(_socket_inodes(pids) & _listening_inodes(), set(),
                         "proses Chromium membuka socket TCP LISTEN")
        cmd = Path(f"/proc/{a.chromium.proc.pid}/cmdline").read_bytes().split(b"\0")
        self.assertIn(b"--remote-debugging-pipe", cmd)
        self.assertFalse([c for c in cmd if c.startswith(b"--remote-debugging-port")])
        self.assertFalse((a.chromium.data_dir / "profile" / "DevToolsActivePort").exists())

    @unittest.skipUnless(os.geteuid() == 0, "pelepasan uid hanya berlaku saat root")
    def test_root_menjalankan_chromium_sebagai_uid_khusus_dengan_sandbox(self):
        a = self.adapter()
        self.open(a)
        pids = ba.processes_mentioning(a.chromium.tmpdir)
        mine = int(_status(os.getpid()).get("Seccomp_filters", "0"))
        renderers = 0
        for pid in pids:
            st = _status(pid)
            self.assertEqual(st["Uid"].split()[0], str(ba.DEFAULT_BROWSER_UID), pid)
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            self.assertNotIn(b"--no-sandbox", cmd)
            if b"--type=renderer" in cmd:
                renderers += 1
                self.assertGreaterEqual(len(st["NSpid"].split()), 2,
                                        "renderer tidak di pid namespace sandbox")
                self.assertGreater(int(st.get("Seccomp_filters", "0")), mine,
                                   "renderer tanpa filter seccomp-bpf Chromium")
        self.assertGreaterEqual(renderers, 1)

    def test_uid_browser_tidak_aman_ditolak(self):
        for uid in (0, 65534, -1, True, os.stat(CHROME).st_uid):
            with self.assertRaises(BrowserStartError, msg=str(uid)):
                ba._check_browser_uid(uid, CHROME)
        ba._check_browser_uid(ba.DEFAULT_BROWSER_UID, CHROME)

    def test_halaman_tidak_bisa_menjangkau_port_loopback_lain(self):
        hits = []
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        srv.settimeout(0.1)
        self.addCleanup(srv.close)
        stop = threading.Event()

        def accept():
            while not stop.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    continue
                hits.append(c.recv(200)[:60])
                c.close()
        th = threading.Thread(target=accept, daemon=True)
        th.start()
        self.addCleanup(stop.set)
        # Kontrol positif: kanari memang menerima koneksi bila dihubungi.
        socket.create_connection(srv.getsockname(), timeout=1).close()
        time.sleep(0.2)
        self.assertEqual(len(hits), 1)
        hits.clear()
        FX.set_probe_port(srv.getsockname()[1])
        a = self.adapter("probe")
        self.wait_state(a, "blank")
        self.assertTrue(a.act(Action("open_home", "blank")).ok)
        # Iframe probe lintas-port memang buram bagi adapter: state boleh
        # unknown(opaque_frame), bukan wajib home. Yang diuji di sini adalah
        # tidak ada koneksi jaringan yang sampai ke kanari.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            obs = a.observe()
            if obs.state == "home" or dict(obs.facts).get("error") == "opaque_frame":
                break
            time.sleep(0.03)
        else:
            self.fail(f"halaman probe tidak teramati; terakhir {obs.state!r} {obs.detail!r}")
        time.sleep(1.5)                      # fetch/img/iframe/WebSocket sempat dicoba
        self.assertEqual(hits, [], "halaman fixture menjangkau port loopback di luar allowlist")

    def test_unduhan_ditolak_dengan_kontrol_positif(self):
        a = self.adapter()
        self.open(a)
        url = FX.url + "/_download"

        def found() -> list[str]:
            out = []
            for root, _, files in os.walk(a.chromium.tmpdir):
                for f in files:
                    p = os.path.join(root, f)
                    try:
                        if os.path.isfile(p) and not os.path.islink(p) \
                                and DOWNLOAD_MARKER in Path(p).read_bytes()[:1 << 20]:
                            out.append(p)
                    except OSError:
                        pass
            return out
        a._test_cdp("Page.navigate", {"url": url})
        time.sleep(1.0)
        self.assertEqual(found(), [])
        # Kontrol positif: bila diizinkan, unduhan memang tertulis dan terdeteksi.
        dest = a.chromium.data_dir / "tmp"
        a._test_cdp("Browser.setDownloadBehavior", {"behavior": "allow",
                                                    "downloadPath": str(dest)}, browser=True)
        a._test_cdp("Page.navigate", {"url": url})
        deadline = time.monotonic() + 5
        while not found() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(found(), "kontrol positif gagal: unduhan tidak terdeteksi")

    def test_induk_mati_chromium_keluar_sendiri_dan_profil_disapu(self):
        code = (
            "import json,sys,time\n"
            f"sys.path.insert(0,{str(HERE)!r})\n"
            "from browser_adapter import BrowserAdapter\n"
            "from fixture_web import FIXTURE_WEB_ACTIONS as A, FIXTURE_WEB_STATE_RULES as R\n"
            f"a=BrowserAdapter({FX.variant_url()!r},state_rules=R,actions=A,chrome_path={CHROME!r})\n"
            "print(json.dumps({'tmp':a.chromium.tmpdir,'pid':a.chromium.proc.pid}),flush=True)\n"
            "time.sleep(60)\n")
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(5), p.stdout.close()))
        info = json.loads(p.stdout.readline() or b"{}")
        tmp = info["tmp"]
        self.assertTrue(ba.processes_mentioning(tmp))
        self.assertEqual(ba.sweep_stale_profiles(), [])        # pemilik hidup: tidak disentuh
        self.assertTrue(os.path.isdir(tmp))
        os.kill(p.pid, signal.SIGKILL)                          # tanpa close()/atexit apa pun
        p.wait(5)
        deadline = time.monotonic() + 5
        while ba.processes_mentioning(tmp) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(ba.processes_mentioning(tmp), [], "Chromium yatim tetap hidup")
        self.assertTrue(os.path.isdir(tmp))                     # sisa direktori: tugas sweep
        self.assertIn(tmp, ba.sweep_stale_profiles())
        self.assertFalse(os.path.exists(tmp))


if __name__ == "__main__":
    unittest.main()
