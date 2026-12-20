"""Test kernel perantara live. Hampir semua memakai FakeClock (deterministik,
cepat); test macet/stop memakai waktu nyata dengan batas kecil."""
from __future__ import annotations

import json
import math
import threading
import time
import unittest

import demo
from adapters import SimulatedAdapter
from kernel import (ActResult, Action, Executor, FakeClock, Observation, RealClock,
                    RunResult)
from playbook import PlaybookError, parse_playbook

LIMITS = {"deadline_s": 30, "stale_after_s": 1.0, "poll_s": 0.02, "max_steps": 50,
          "max_visits": 5, "observe_timeout_s": 1.0, "act_timeout_s": 1.0,
          "unknown_grace_s": 0}


def demo_pb(**limits):
    obj = json.loads(demo.PLAYBOOK_PATH.read_text(encoding="utf-8"))
    obj["limits"].update(limits)
    return parse_playbook(obj, demo.ACTIONS)


def make_pb(rules, goal=("done",), interrupts=(), sensitive=(), initial=(), allowed=None,
            gmc=0.9, **limits):
    allowed = allowed if allowed is not None else sorted({a for r in rules for a in r.get("do", [])})
    return parse_playbook({
        "name": "uji", "version": 1, "goal": list(goal), "allowed_actions": list(allowed),
        "interrupts": list(interrupts), "sensitive_states": list(sensitive),
        "initial": list(initial), "goal_min_confidence": gmc,
        "limits": {**LIMITS, **limits}, "rules": rules})


class ScriptedAdapter:
    """Adapter uji: observe_fn(now, seq) -> Observation, act_fn(action, now) -> ActResult."""

    def __init__(self, clock, observe_fn, act_fn=None, caps=()):
        self.clock, self.observe_fn, self.act_fn = clock, observe_fn, act_fn
        self.caps = frozenset(caps)
        self.seq = 0
        self.acts: list[str] = []

    def capabilities(self):
        return self.caps

    def observe(self):
        self.seq += 1
        return self.observe_fn(self.clock.now(), self.seq)

    def act(self, action: Action):
        self.acts.append(action.name)
        now = self.clock.now()
        return self.act_fn(action, now) if self.act_fn else ActResult(True, now)


def sim(clock, **kw):
    return demo.make_sim(clock, **kw)


def run_demo(clock, adapter=None, pb=None, **sim_kw):
    adapter = adapter or sim(clock, **sim_kw)
    return Executor(adapter, pb or demo_pb(), clock=clock).run(), adapter


class TestKontrakData(unittest.TestCase):
    def test_observation_wajib_captured_at_dan_seq(self):
        with self.assertRaises(TypeError):
            Observation("home")  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            Observation("home", 1.0)  # type: ignore[call-arg]
        o = Observation("home", 1.0, 3, facts={"hp": 5})
        with self.assertRaises(TypeError):
            o.facts["hp"] = 6  # facts read-only

    def test_executor_menolak_bukan_playbook_dan_adapter_tanpa_capabilities(self):
        clock = FakeClock()
        with self.assertRaises(TypeError):
            Executor(sim(clock), {"name": "x"}, clock=clock)  # type: ignore[arg-type]

        class NoCaps:
            def observe(self): ...
            def act(self, a): ...
        with self.assertRaises(TypeError):
            Executor(NoCaps(), demo_pb(), clock=clock)

    def test_executor_menolak_playbook_di_luar_capabilities(self):
        clock = FakeClock()
        adapter = SimulatedAdapter("home", clock=clock, transitions=demo.TRANSITIONS,
                                   capabilities={"open_job", "fill_form", "dismiss_popup"})
        with self.assertRaises(PlaybookError) as cm:
            Executor(adapter, demo_pb(), clock=clock)
        self.assertIn("capabilities", str(cm.exception))


class TestJalurDemo(unittest.TestCase):
    def test_happy_path_goal_dengan_atribusi_benar(self):
        r, s = demo.scenario_happy(FakeClock())
        self.assertEqual((r.status, r.code, r.state), ("goal", "goal", "done"))
        self.assertEqual(s.actions_taken, ["open_job", "fill_form", "submit"])
        got = [(t.from_state, t.actions, t.to_state, t.kind) for t in r.transitions]
        self.assertEqual(got, [
            ("home", ("open_job",), "loading", "aksi"),
            ("loading", (), "job_form", "tunggu"),
            ("job_form", ("fill_form", "submit"), "submitting", "aksi"),
            ("submitting", (), "done", "tunggu"),
        ])
        self.assertEqual(r.steps, 4)
        # Jam virtual: 0.05 + 0.3 + 0.05 + 0.2 = 0.6s ditambah kuantisasi polling.
        self.assertAlmostEqual(r.elapsed_s, 0.6, delta=0.1)

    def test_popup_saat_loading_ditangani_sebagai_interrupt(self):
        r, s = demo.scenario_popup(FakeClock())
        self.assertEqual(r.status, "goal")
        self.assertEqual(s.actions_taken, ["open_job", "dismiss_popup", "fill_form", "submit"])
        kinds = [(t.from_state, t.to_state, t.kind, t.via) for t in r.transitions]
        self.assertIn(("popup_notice", "loading", "interrupt", ()), kinds)
        self.assertIn(("loading", "job_form", "tunggu", ("popup_notice",)), kinds)

    def test_popup_tak_dikenal_eskalasi(self):
        r, s = demo.scenario_unknown(FakeClock())
        self.assertEqual((r.status, r.code), ("escalate", "unknown_state"))
        self.assertIn("popup_promo_baru", r.reason)
        self.assertEqual(r.rule_state, "loading")
        self.assertEqual(s.actions_taken, ["open_job"])

    def test_state_sensitif_eskalasi(self):
        r, s = demo.scenario_sensitive(FakeClock())
        self.assertEqual((r.status, r.code, r.state), ("escalate", "sensitive", "session_expired"))
        self.assertEqual(r.available_actions, ())

    def test_aksi_tanpa_efek_retry_lalu_eskalasi(self):
        r, s = demo.scenario_noop(FakeClock())
        self.assertEqual((r.status, r.code), ("escalate", "no_transition"))
        self.assertEqual(s.actions_taken, ["open_job", "open_job"])  # retry=1
        self.assertEqual(r.available_actions, ("open_job",))
        self.assertAlmostEqual(r.elapsed_s, 2.0, delta=0.05)


class TestWatchdog(unittest.TestCase):
    def test_observasi_basi_di_awal_tidak_bertindak(self):
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now - 5, seq),
                            caps=demo.ACTIONS)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual((r.status, r.code), ("escalate", "stale"))
        self.assertEqual(a.acts, [])

    def test_observasi_basi_di_fase_verifikasi(self):
        clock = FakeClock()
        frozen = {}

        def obs(now, seq):
            if "t" in frozen:  # frame membeku setelah aksi
                return Observation("loading", frozen["t"], 99)
            return Observation("home", now, seq)

        def act(action, now):
            frozen["t"] = now
            return ActResult(True, now)

        a = ScriptedAdapter(clock, obs, act, caps=demo.ACTIONS)
        r = Executor(a, demo_pb(stale_after_s=0.5), clock=clock).run()
        # frame beku pertama (captured_at == sent_at) sah memverifikasi home->loading,
        # lalu rule tunggu loading mendeteksi frame tidak pernah segar lagi.
        self.assertEqual((r.status, r.code), ("escalate", "stale"))
        self.assertEqual(r.rule_state, "loading")

    def test_kausalitas_frame_lag_tidak_memverifikasi_sebelum_aksi(self):
        clock = FakeClock()
        t0 = clock.now()
        r, s = run_demo(clock, frame_lag_s=0.1)
        self.assertEqual(r.status, "goal")
        first = r.transitions[0]
        # efek aksi 0.05s + umur frame 0.1s: verifikasi paling cepat 0.15s.
        self.assertGreaterEqual(first.at_s, 0.15 - 1e-9)
        self.assertGreaterEqual(clock.now() - t0, 0.6)

    def test_kausalitas_frame_pra_aksi_berbeda_adalah_race(self):
        clock = FakeClock()
        sent = {}

        def obs(now, seq):
            if "t" in sent:  # frame 'loading' tertangkap SEBELUM aksi terkirim
                return Observation("loading", sent["t"] - 0.005, seq)
            return Observation("home", now, seq)

        def act(action, now):
            clock.advance(0.01)  # aksi butuh 10ms
            sent["t"] = clock.now()
            return ActResult(True, sent["t"])

        a = ScriptedAdapter(clock, obs, act, caps=demo.ACTIONS)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual((r.status, r.code), ("escalate", "race_before_act"))
        self.assertEqual(r.transitions, [])

    def test_tanpa_observasi_pasca_aksi_eskalasi_bukan_retry(self):
        clock = FakeClock()
        t_fixed = {}

        def obs(now, seq):
            t = t_fixed.setdefault("t", now)  # frame tidak pernah diperbarui
            return Observation("home", t, 1)

        def act(action, now):
            clock.advance(0.01)  # aksi butuh 10ms: sent_at > captured_at frame beku
            return ActResult(True, clock.now())

        a = ScriptedAdapter(clock, obs, act, caps=demo.ACTIONS)
        r = Executor(a, demo_pb(stale_after_s=5), clock=clock).run()
        self.assertEqual((r.status, r.code), ("escalate", "no_post_action_observation"))
        self.assertEqual(a.acts, ["open_job"])  # tidak retry tanpa bukti

    def test_state_dikenal_tak_diharapkan_langsung_eskalasi(self):
        clock = FakeClock()
        tr = dict(demo.TRANSITIONS)
        tr[("home", "open_job")] = ("job_form", 0.05)  # lompat, bukan loading
        r, s = run_demo(clock, transitions=tr)
        self.assertEqual((r.status, r.code, r.state), ("escalate", "unexpected_state", "job_form"))
        self.assertLess(r.elapsed_s, 0.1)  # tidak menunggu timeout 1s
        self.assertEqual(s.actions_taken, ["open_job"])  # tidak lanjut submit

    def test_rule_tunggu_melewati_max_wait(self):
        clock = FakeClock()
        s = SimulatedAdapter("home", clock=clock, transitions=demo.TRANSITIONS,
                             auto={"loading": ("job_form", 10.0)}, capabilities=demo.ACTIONS)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.status, r.code, r.rule_state), ("escalate", "wait_exceeded", "loading"))
        self.assertAlmostEqual(r.elapsed_s, 0.05 + 3.0, delta=0.05)

    def test_deadline_total(self):
        clock = FakeClock()
        r, _ = run_demo(clock, pb=demo_pb(deadline_s=0.2))
        self.assertEqual((r.status, r.code), ("escalate", "deadline"))
        self.assertAlmostEqual(r.elapsed_s, 0.2, delta=0.021)

    def test_max_steps(self):
        clock = FakeClock()
        r, _ = run_demo(clock, pb=demo_pb(max_steps=2))
        self.assertEqual((r.status, r.code), ("escalate", "max_steps"))
        self.assertEqual(r.steps, 3)


class TestKeyakinanDanSensitif(unittest.TestCase):
    def test_goal_dengan_keyakinan_rendah_bukan_goal(self):
        r, _ = run_demo(FakeClock(), confidence={"done": 0.5})
        self.assertEqual((r.status, r.code, r.state), ("escalate", "low_confidence", "done"))

    def test_goal_tepat_di_ambang_diterima(self):
        r, _ = run_demo(FakeClock(), confidence={"done": 0.9})
        self.assertEqual(r.status, "goal")

    def test_rule_keyakinan_rendah_tidak_bertindak(self):
        clock = FakeClock()
        r, s = run_demo(clock, confidence={"home": 0.5})
        self.assertEqual((r.status, r.code), ("escalate", "low_confidence"))
        self.assertEqual(s.actions_taken, [])

    def test_sensitif_bawaan_walau_tidak_ditulis_dan_keyakinan_rendah(self):
        clock = FakeClock()
        s = sim(clock, confidence={"captcha": 0.1})
        s.inject("captcha", at=clock.now() + 0.15)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.status, r.code, r.state), ("escalate", "sensitive", "captcha"))

    def test_sensitif_di_awal_tanpa_aksi(self):
        clock = FakeClock()
        s = SimulatedAdapter("login_required", clock=clock, transitions=demo.TRANSITIONS,
                             capabilities=demo.ACTIONS)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual(r.code, "sensitive")
        self.assertEqual(s.actions_taken, [])

    def test_unknown_grace_mentoleransi_kedip_singkat(self):
        clock = FakeClock()

        def scenario(grace):
            s = sim(clock)
            t = clock.now()
            s.inject("unknown", at=t + 0.15)
            s.inject("loading", at=t + 0.19)
            return Executor(s, demo_pb(unknown_grace_s=grace), clock=clock).run()

        self.assertEqual(scenario(0.1).status, "goal")
        r = scenario(0)
        self.assertEqual((r.status, r.code), ("escalate", "unknown_state"))

    def test_unknown_grace_habis_eskalasi(self):
        clock = FakeClock()
        s = sim(clock)
        s.inject("unknown", at=clock.now() + 0.15)
        r = Executor(s, demo_pb(unknown_grace_s=0.1), clock=clock).run()
        self.assertEqual((r.status, r.code), ("escalate", "unknown_state"))
        self.assertIn("unknown_grace_s", r.reason)

    def test_state_awal_bukan_initial(self):
        clock = FakeClock()
        s = SimulatedAdapter("job_form", clock=clock, transitions=demo.TRANSITIONS,
                             capabilities=demo.ACTIONS)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.status, r.code), ("escalate", "initial_unexpected"))
        self.assertEqual(s.actions_taken, [])

    def test_goal_sejak_awal(self):
        clock = FakeClock()
        s = SimulatedAdapter("done", clock=clock, capabilities=demo.ACTIONS)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.status, r.steps, s.actions_taken), ("goal", 0, []))


class TestAdapterGagal(unittest.TestCase):
    def test_observe_exception_eskalasi(self):
        clock = FakeClock()

        def obs(now, seq):
            raise ConnectionError("kabel lepas")

        r = Executor(ScriptedAdapter(clock, obs, caps=demo.ACTIONS), demo_pb(), clock=clock).run()
        self.assertEqual((r.status, r.code), ("escalate", "observe_error"))
        self.assertIn("kabel lepas", r.reason)

    def test_act_exception_eskalasi_status_aksi_tidak_diketahui(self):
        clock = FakeClock()

        def act(action, now):
            raise RuntimeError("adb error")

        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now, seq), act,
                            caps=demo.ACTIONS)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual((r.code, r.last_action, r.last_action_ok), ("act_error", "open_job", None))

    def test_act_ok_false_eskalasi_tanpa_retry_walau_retry_safe(self):
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now, seq),
                            lambda action, now: ActResult(False, now, "layar terkunci"),
                            caps=demo.ACTIONS)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual((r.code, r.last_action_ok), ("act_failed", False))
        self.assertEqual(a.acts, ["open_job"])
        self.assertIn("layar terkunci", r.reason)

    def test_sent_at_di_luar_jendela_panggilan_ditolak(self):
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now, seq),
                            lambda action, now: ActResult(True, now - 5), caps=demo.ACTIONS)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual(r.code, "bad_act_result")

    def test_act_mengembalikan_bukan_actresult(self):
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now, seq),
                            lambda action, now: None, caps=demo.ACTIONS)
        self.assertEqual(Executor(a, demo_pb(), clock=clock).run().code, "bad_act_result")

    def test_observasi_cacat(self):
        cases = {
            "masa depan": lambda now, seq: Observation("home", now + 1, seq),
            "confidence NaN": lambda now, seq: Observation("home", now, seq, confidence=math.nan),
            "captured_at None": lambda now, seq: Observation("home", None, seq),  # type: ignore
            "bukan Observation": lambda now, seq: {"state": "home"},
            "state kosong": lambda now, seq: Observation("", now, seq),
        }
        for name, fn in cases.items():
            with self.subTest(name):
                clock = FakeClock()
                a = ScriptedAdapter(clock, fn, caps=demo.ACTIONS)
                r = Executor(a, demo_pb(), clock=clock).run()
                self.assertEqual((r.status, r.code), ("escalate", "bad_observation"))
                self.assertEqual(a.acts, [])

    def test_seq_mundur(self):
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("home", now, 100 - seq),
                            caps=demo.ACTIONS)
        a.act_fn = lambda action, now: ActResult(True, now)
        r = Executor(a, demo_pb(), clock=clock).run()
        self.assertEqual(r.code, "bad_observation")
        self.assertIn("seq mundur", r.reason)

    def test_allowlist_adapter_menolak_aksi(self):
        clock = FakeClock()
        s = SimulatedAdapter("home", clock=clock, transitions=demo.TRANSITIONS, auto=demo.AUTO,
                             capabilities=demo.ACTIONS,
                             allowed_actions={"open_job", "fill_form", "dismiss_popup"})
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.code, r.last_action, r.last_action_ok),
                         ("act_failed", "submit", False))
        self.assertIn("allowlist", r.reason)
        self.assertNotIn("submit", s.actions_taken)
        self.assertEqual(s.current_state, "job_form")  # tidak ada efek


class TestMacet(unittest.TestCase):
    """Batas waktu observe/act memakai waktu nyata (thread)."""

    def _blocking(self, clock, block_observe=False, block_act=False):
        gate = threading.Event()

        def obs(now, seq):
            if block_observe and not gate.is_set():
                gate.wait(5)
            return Observation("home" if not gate.is_set() or not block_observe else "done", now, seq)

        def act(action, now):
            if block_act:
                gate.wait(5)
            return ActResult(True, now)

        self.addCleanup(gate.set)
        return ScriptedAdapter(clock, obs, act, caps=demo.ACTIONS), gate

    def test_observe_macet_eskalasi_dan_executor_tetap_macet_sampai_pulih(self):
        clock = FakeClock()
        a, gate = self._blocking(clock, block_observe=True)
        ex = Executor(a, demo_pb(observe_timeout_s=0.05), clock=clock)
        t = time.monotonic()
        r = ex.run()
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual((r.status, r.code), ("escalate", "wedged"))
        r2 = ex.run()  # panggilan lama belum kembali: jangan panggil adapter lagi
        self.assertEqual(r2.code, "wedged")
        self.assertEqual(r2.observations, 0)
        gate.set()
        ex._wedged[1].join(2)
        r3 = ex.run()
        self.assertEqual(r3.status, "goal")
        self.assertIn("pulih", [e["ev"] for e in r3.events])

    def test_act_macet_atribusi_aksi_tidak_diketahui(self):
        clock = FakeClock()
        a, _ = self._blocking(clock, block_act=True)
        r = Executor(a, demo_pb(act_timeout_s=0.05), clock=clock).run()
        self.assertEqual((r.code, r.last_action, r.last_action_ok, r.rule_state),
                         ("wedged", "open_job", None, "home"))
        self.assertIn("mungkin tetap terjadi", r.reason)

    def test_run_paralel_ditolak(self):
        clock = FakeClock()
        a, gate = self._blocking(clock, block_observe=True)
        ex = Executor(a, demo_pb(observe_timeout_s=3), clock=clock)
        th = threading.Thread(target=ex.run)
        th.start()
        time.sleep(0.05)
        with self.assertRaises(RuntimeError):
            ex.run()
        gate.set()
        th.join(3)


class TestRetryDanKunjungan(unittest.TestCase):
    @staticmethod
    def _two_press_adapter(clock, done_after_b=2):
        """'tap' di A baru berefek pada tekanan ke-2 tiap kunjungan; 'back' di B
        kembali ke A, kecuali kunjungan B ke-`done_after_b` menuju done."""
        st = {"s": "A", "press": 0, "b": 0}

        def obs(now, seq):
            return Observation(st["s"], now, seq)

        def act(action, now):
            if st["s"] == "A" and action.name == "tap":
                st["press"] += 1
                if st["press"] == 2:
                    st["s"], st["press"] = "B", 0
            elif st["s"] == "B" and action.name == "back":
                st["b"] += 1
                st["s"] = "done" if st["b"] == done_after_b else "A"
            return ActResult(True, now)

        return ScriptedAdapter(clock, obs, act, caps={"tap", "back"})

    RULES = [
        {"state": "A", "do": ["tap"], "expect": ["B"], "timeout_s": 0.1,
         "retry": 1, "retry_safe": True},
        {"state": "B", "do": ["back"], "expect": ["A", "done"], "timeout_s": 0.1},
    ]

    def test_retry_reset_setelah_sukses(self):
        clock = FakeClock()
        a = self._two_press_adapter(clock)
        r = Executor(a, make_pb(self.RULES), clock=clock).run()
        self.assertEqual(r.status, "goal", r.reason)
        self.assertEqual(a.acts, ["tap", "tap", "back", "tap", "tap", "back"])
        self.assertEqual([t.attempt for t in r.transitions if t.from_state == "A"], [2, 2])

    def test_retry_hanya_bila_retry_safe(self):
        rules = [{"state": "A", "do": ["tap"], "expect": ["done"], "timeout_s": 0.1}]
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("A", now, seq), caps={"tap"})
        r = Executor(a, make_pb(rules), clock=clock).run()
        self.assertEqual((r.code, a.acts), ("no_transition", ["tap"]))

    def test_retry_terbatas(self):
        rules = [{"state": "A", "do": ["tap"], "expect": ["done"], "timeout_s": 0.1,
                  "retry": 2, "retry_safe": True}]
        clock = FakeClock()
        a = ScriptedAdapter(clock, lambda now, seq: Observation("A", now, seq), caps={"tap"})
        r = Executor(a, make_pb(rules), clock=clock).run()
        self.assertEqual((r.code, a.acts), ("no_transition", ["tap"] * 3))
        self.assertIn("2 retry", r.reason)

    def test_max_visits_memutus_loop(self):
        clock = FakeClock()
        a = self._two_press_adapter(clock, done_after_b=99)
        r = Executor(a, make_pb(self.RULES, max_visits=2), clock=clock).run()
        self.assertEqual((r.code, r.state), ("max_visits", "A"))
        self.assertEqual(a.acts.count("back"), 2)

    def test_max_visits_per_rule(self):
        rules = [dict(self.RULES[0]), dict(self.RULES[1], max_visits=1)]
        clock = FakeClock()
        a = self._two_press_adapter(clock)
        r = Executor(a, make_pb(rules), clock=clock).run()
        self.assertEqual((r.code, r.state), ("max_visits", "B"))


class TestAtribusi(unittest.TestCase):
    def test_aksi_kedua_gagal_dilaporkan_sebagai_aksi_terakhir(self):
        clock = FakeClock()
        st = {"s": "form"}

        def act(action, now):
            return ActResult(action.name != "submit", now, "server menolak")

        a = ScriptedAdapter(clock, lambda now, seq: Observation(st["s"], now, seq), act,
                            caps={"fill", "submit"})
        rules = [{"state": "form", "do": ["fill", "submit"], "expect": ["done"], "timeout_s": 0.5}]
        r = Executor(a, make_pb(rules), clock=clock).run()
        self.assertEqual((r.last_action, r.last_action_ok, r.rule_state),
                         ("submit", False, "form"))
        self.assertEqual(a.acts, ["fill", "submit"])

    def test_kegagalan_di_interrupt_bersarang_atribusi_ke_interrupt(self):
        clock = FakeClock()
        s = SimulatedAdapter("home", clock=clock, transitions=demo.TRANSITIONS, auto=demo.AUTO,
                             capabilities=demo.ACTIONS,
                             allowed_actions={"open_job", "fill_form", "submit"})
        s.inject("popup_notice", at=clock.now() + 0.15)
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual((r.code, r.rule_state, r.last_action, r.state),
                         ("act_failed", "popup_notice", "dismiss_popup", "popup_notice"))

    def test_interrupt_di_awal_ditangani(self):
        clock = FakeClock()
        s = sim(clock)
        s.inject("popup_notice")
        r, _ = run_demo(clock, adapter=s)
        self.assertEqual(r.status, "goal")
        self.assertEqual(s.actions_taken[0], "dismiss_popup")
        self.assertEqual(r.transitions[0].kind, "interrupt")


class TestStopDanLog(unittest.TestCase):
    def test_stop_sebelum_mulai_tidak_bertindak(self):
        clock = FakeClock()
        stop = threading.Event()
        stop.set()
        s = sim(clock)
        r = Executor(s, demo_pb(), clock=clock).run(stop)
        self.assertEqual((r.status, r.code, s.actions_taken), ("stopped", "stopped", []))

    def test_stop_saat_menunggu(self):
        clock = FakeClock()
        stop = threading.Event()
        clock.call_at(clock.now() + 0.2, stop.set)
        s = sim(clock)
        r = Executor(s, demo_pb(), clock=clock).run(stop)
        self.assertEqual((r.status, r.state, r.rule_state), ("stopped", "loading", "loading"))
        self.assertEqual(s.actions_taken, ["open_job"])

    def test_stop_responsif_dengan_jam_nyata(self):
        clock = RealClock()
        s = SimulatedAdapter("home", clock=clock, transitions=demo.TRANSITIONS,
                             auto={"loading": ("job_form", 60)}, capabilities=demo.ACTIONS)
        stop = threading.Event()
        timer = threading.Timer(0.15, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        t = time.monotonic()
        r = Executor(s, demo_pb(poll_s=0.5), clock=clock).run(stop)
        self.assertEqual(r.status, "stopped")
        self.assertLess(time.monotonic() - t, 0.5)

    def test_log_bersih_per_run(self):
        clock = FakeClock()
        s = sim(clock)
        ex = Executor(s, demo_pb(), clock=clock)
        r1 = ex.run()
        r2 = ex.run()  # sim sudah di 'done'
        self.assertEqual(r1.status, "goal")
        self.assertEqual(len(r1.transitions), 4)
        self.assertEqual((r2.status, r2.transitions, r2.steps), ("goal", [], 0))
        self.assertEqual([e["ev"] for e in r2.events].count("mulai"), 1)
        self.assertEqual(r2.events[0]["t"], 0)
        self.assertEqual(len(r1.transitions), 4)  # hasil run 1 tidak ikut berubah
        self.assertTrue(all(isinstance(line, str) for line in r1.log_lines()))

    def test_paket_eskalasi_berisi_konteks(self):
        r, _ = demo.scenario_noop(FakeClock())
        self.assertIsInstance(r, RunResult)
        self.assertEqual(r.playbook, "demo-formulir")
        self.assertEqual(r.last_observation.state, "home")
        self.assertEqual((r.last_action, r.last_action_ok), ("open_job", True))
        self.assertFalse(r.ok)

    def test_on_event_live_sama_dengan_log_akhir(self):
        clock = FakeClock()
        seen: list[dict] = []
        ex = Executor(sim(clock), demo_pb(), clock=clock, on_event=seen.append)
        r = ex.run()
        self.assertTrue(r.ok)
        self.assertEqual(seen, r.events)
        self.assertEqual(seen[-1]["ev"], "selesai")

    def test_on_event_live_terjadi_sebelum_run_selesai(self):
        # Event "aksi" harus sampai ke pengamat saat act berikutnya belum terjadi.
        clock = FakeClock()
        adapter = sim(clock)
        at_event: list[int] = []

        def watch(e):
            if e["ev"] == "aksi":
                at_event.append(len(adapter.actions_taken))
        Executor(adapter, demo_pb(), clock=clock, on_event=watch).run()
        self.assertEqual(at_event, [1, 2, 3])

    def test_on_event_exception_tidak_mengubah_run(self):
        clock = FakeClock()

        def boom(e):
            raise RuntimeError("pengamat rusak")
        r = Executor(sim(clock), demo_pb(), clock=clock, on_event=boom).run()
        self.assertEqual((r.status, r.code), ("goal", "goal"))


class TestFakeClock(unittest.TestCase):
    def test_timer_dan_advance(self):
        c = FakeClock(0)
        hits = []
        c.call_at(0.5, lambda: hits.append(c.now()))
        c.sleep(1.0)
        self.assertEqual((hits, c.now()), ([0.5], 1.0))

    def test_sleep_berhenti_saat_stop_diset_timer(self):
        c = FakeClock(0)
        stop = threading.Event()
        c.call_at(0.3, stop.set)
        c.sleep(10, stop)
        self.assertEqual(c.now(), 0.3)


if __name__ == "__main__":
    unittest.main()
