"""Test loader + validator playbook JSON."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

import demo
from playbook import (DEFAULT_SENSITIVE_STATES, PlaybookError, load_playbook, loads_strict,
                      parse_playbook, validate)


def base() -> dict:
    return {
        "name": "uji", "version": 1, "goal": ["done"],
        "allowed_actions": ["go", "close"],
        "interrupts": ["popup"],
        "rules": [
            {"state": "start", "do": ["go"], "expect": ["wait"], "timeout_s": 1},
            {"state": "wait", "expect": ["done"], "max_wait_s": 2},
            {"state": "popup", "do": ["close"], "timeout_s": 1},
        ],
    }


class TestPlaybook(unittest.TestCase):
    def rejects(self, obj, *fragments, capabilities=None):
        with self.assertRaises(PlaybookError) as cm:
            parse_playbook(obj, capabilities)
        msg = str(cm.exception)
        for f in fragments:
            self.assertIn(f, msg)
        return cm.exception

    def mutate(self, fn):
        obj = copy.deepcopy(base())
        fn(obj)
        return obj

    # ---------------- jalur valid

    def test_base_valid(self):
        pb = parse_playbook(base(), capabilities={"go", "close"})
        self.assertEqual(pb.goal, frozenset({"done"}))
        self.assertTrue(pb.rules["wait"].is_wait)
        self.assertEqual(pb.rules["start"].do, ("go",))

    def test_demo_json_valid_dengan_capabilities_sim(self):
        pb = load_playbook(demo.PLAYBOOK_PATH, capabilities=demo.ACTIONS)
        self.assertEqual(pb.name, "demo-formulir")
        self.assertIn("session_expired", pb.sensitive)
        self.assertTrue(DEFAULT_SENSITIVE_STATES <= pb.sensitive)
        self.assertFalse(pb.rules["job_form"].retry_safe)
        self.assertEqual(pb.limits.max_visits, 3)

    def test_playbook_immutable(self):
        pb = parse_playbook(base())
        with self.assertRaises(TypeError):
            pb.rules["x"] = pb.rules["start"]  # type: ignore[index]
        with self.assertRaises(Exception):
            pb.name = "lain"  # type: ignore[misc]

    def test_min_confidence_for(self):
        pb = parse_playbook(self.mutate(lambda o: o.update(goal_min_confidence=0.95)))
        self.assertEqual(pb.min_confidence_for("done"), 0.95)
        self.assertEqual(pb.min_confidence_for("start"), 0.85)
        self.assertEqual(pb.min_confidence_for("asing"), 1.0)

    # ---------------- JSON ketat

    def test_kunci_duplikat_dan_nan_ditolak(self):
        with self.assertRaises(ValueError):
            loads_strict('{"a": 1, "a": 2}')
        with self.assertRaises(ValueError):
            loads_strict('{"a": NaN}')
        with self.assertRaises(ValueError):
            loads_strict('{"a": Infinity}')

    def test_load_file_hilang_dan_json_rusak(self):
        with self.assertRaises(PlaybookError):
            load_playbook("/nonexistent/tidak_ada.json")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rusak.json"
            p.write_text('{"name": "x", "name": "y"}', encoding="utf-8")
            with self.assertRaises(PlaybookError) as cm:
                load_playbook(p)
            self.assertIn("duplikat", str(cm.exception))
            p.write_text(json.dumps(base()), encoding="utf-8")
            self.assertEqual(load_playbook(p).name, "uji")

    # ---------------- struktur & tipe

    def test_bukan_objek_dan_kunci_wajib(self):
        self.rejects([], "objek")
        self.rejects({"name": "x"}, "'version'", "'goal'", "'allowed_actions'", "'rules'")

    def test_kunci_tak_dikenal(self):
        self.rejects(self.mutate(lambda o: o.update(extra=1)), "'extra'")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(onunknown="tap")), "'onunknown'")
        self.rejects(self.mutate(lambda o: o.update(limits={"deadline": 3})), "'deadline'")

    def test_tipe_salah(self):
        self.rejects(self.mutate(lambda o: o["rules"][0].update(timeout_s="1")), "timeout_s")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(timeout_s=True)), "timeout_s")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(retry=1.5)), "retry")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(retry_safe="ya")), "retry_safe")
        self.rejects(self.mutate(lambda o: o.update(limits={"max_steps": 2.5})), "max_steps")
        self.rejects(self.mutate(lambda o: o.update(goal="done")), "'goal'")
        self.rejects(self.mutate(lambda o: o.update(goal=["done", "done"])), "duplikat")
        self.rejects(self.mutate(lambda o: o["rules"].append("x")), "rule wajib objek")

    def test_rule_ganda(self):
        self.rejects(self.mutate(lambda o: o["rules"].append(dict(o["rules"][0]))),
                     "lebih dari sekali")

    # ---------------- semantik

    def test_rule_aksi_wajib_timeout(self):
        self.rejects(self.mutate(lambda o: o["rules"][0].pop("timeout_s")), "timeout_s > 0")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(timeout_s=0)), "timeout_s > 0")

    def test_rule_tunggu_wajib_max_wait_dan_tanpa_retry(self):
        self.rejects(self.mutate(lambda o: o["rules"][1].pop("max_wait_s")), "max_wait_s > 0")
        self.rejects(self.mutate(lambda o: o["rules"][1].update(retry=1, retry_safe=True)),
                     "tidak boleh retry")
        self.rejects(self.mutate(lambda o: o["rules"][1].update(timeout_s=1)),
                     "tidak berlaku untuk rule tunggu")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(max_wait_s=1)),
                     "hanya untuk rule tunggu")

    def test_retry_wajib_retry_safe(self):
        self.rejects(self.mutate(lambda o: o["rules"][0].update(retry=1)), "retry_safe=true")
        parse_playbook(self.mutate(lambda o: o["rules"][0].update(retry=1, retry_safe=True)))
        self.rejects(self.mutate(lambda o: o["rules"][0].update(retry=-1)), "retry wajib >= 0")

    def test_state_sensitif_tidak_boleh_punya_aksi(self):
        def f(o):
            o["sensitive_states"] = ["confirm_pay"]
            o["rules"].append({"state": "confirm_pay", "do": ["go"], "expect": ["done"],
                               "timeout_s": 1})
        self.rejects(self.mutate(f), "sensitif tidak boleh punya 'do'")

    def test_sensitif_bawaan_tidak_boleh_punya_aksi(self):
        def f(o):
            o["rules"].append({"state": "captcha", "do": ["go"], "expect": ["done"],
                               "timeout_s": 1})
        self.rejects(self.mutate(f), "sensitif tidak boleh punya 'do'")

    def test_aksi_wajib_di_allowlist_dan_capabilities(self):
        self.rejects(self.mutate(lambda o: o["rules"][0].update(do=["hapus"])), "allowed_actions")
        self.rejects(base(), "capabilities", capabilities={"go"})

    def test_expect_tidak_dikenal_atau_diri_sendiri(self):
        self.rejects(self.mutate(lambda o: o["rules"][0].update(expect=["antah"])), "'antah'")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(expect=["start", "wait"])),
                     "asalnya sendiri")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(expect=[])), "expect wajib")

    def test_interrupt_boleh_tanpa_expect_tapi_wajib_rule(self):
        parse_playbook(base())  # popup tanpa expect: sah
        self.rejects(self.mutate(lambda o: o["rules"].pop(2)), "interrupt 'popup' wajib punya rule")

    def test_goal(self):
        self.rejects(self.mutate(lambda o: o.update(goal=[])), "goal wajib")
        self.rejects(self.mutate(lambda o: o["rules"].append(
            {"state": "done", "expect": ["start"], "max_wait_s": 1})), "goal 'done' tidak boleh punya rule")
        self.rejects(self.mutate(lambda o: o.update(sensitive_states=["done"])), "juga sensitif")
        self.rejects(self.mutate(lambda o: o.update(interrupts=["popup", "done"])),
                     "tidak boleh jadi interrupt")
        self.rejects(self.mutate(lambda o: o.update(goal_min_confidence=0)), "goal_min_confidence")

    def test_goal_tidak_terjangkau(self):
        def f(o):
            o["rules"].append({"state": "loop_a", "do": ["go"], "expect": ["loop_b"], "timeout_s": 1})
            o["rules"].append({"state": "loop_b", "do": ["go"], "expect": ["loop_a"], "timeout_s": 1})
        self.rejects(self.mutate(f), "tidak terjangkau dari state 'loop_a'")

    def test_label_unknown_dicadangkan(self):
        self.rejects(self.mutate(lambda o: o.update(initial=["unknown"])), "label cadangan")

    def test_initial_wajib_punya_rule(self):
        self.rejects(self.mutate(lambda o: o.update(initial=["entah"])), "initial 'entah'")

    def test_limits_tidak_valid(self):
        self.rejects(self.mutate(lambda o: o.update(limits={"poll_s": 0})), "poll_s wajib > 0")
        self.rejects(self.mutate(lambda o: o.update(limits={"max_steps": 0})), "max_steps wajib >= 1")
        self.rejects(self.mutate(lambda o: o.update(limits={"unknown_grace_s": -1})), "unknown_grace_s")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(min_confidence=1.5)), "min_confidence")
        self.rejects(self.mutate(lambda o: o["rules"][0].update(max_visits=0)), "max_visits wajib >= 1")

    def test_semua_kesalahan_dilaporkan_sekaligus(self):
        def f(o):
            o["rules"][0].update(do=["hapus"], retry=2)
            o["rules"][1].pop("max_wait_s")
        err = self.rejects(self.mutate(f))
        self.assertGreaterEqual(len(err.errors), 3)

    def test_validate_bisa_dipakai_langsung(self):
        pb = parse_playbook(base())
        self.assertEqual(validate(pb), [])
        self.assertTrue(validate(pb, capabilities=set()))


if __name__ == "__main__":
    unittest.main()
