"""Policy Muse Bridge: dump guard, affirmation, recording, shadow,
redaksi, capture, dan golden vectors lintas repo."""
import json
import re
import unittest
from pathlib import Path

from bridge_policy import (
    AffirmationLedger,
    AffirmationOption,
    DumpContext,
    DumpGate,
    RecordingSignals,
    capture_plan,
    check_action,
    event_log_sink,
    classify_accessibility_stability,
    evaluate_shadow,
    recording_display,
    redact_notification,
    validate_diagnosis,
)

VECTORS = json.loads(
    (Path(__file__).parent / "policy_vectors" / "bridge_policy.json")
    .read_text(encoding="utf-8"))


def executable_option(**kwargs):
    return AffirmationOption(
        label=kwargs.pop("label", "Buka Aplikasi"),
        plan=({"action": "tap_text", "text": "Aplikasi"},),
        context="Settings foreground",
        risk="navigation",
        screen_requirement={"package": "com.android.settings"},
        **kwargs,
    )


class DumpGateTest(unittest.TestCase):
    def test_golden_vectors(self):
        for case in VECTORS["dump_gate"]:
            with self.subTest(case["name"]):
                gate = DumpGate(cooldown_s=0)
                decision = gate.allow_dump(
                    DumpContext(**case["context"]), now=100.0)
                self.assertEqual(decision.allowed, case["allowed"])
                self.assertEqual(decision.reason, case["reason"])
                self.assertEqual(decision.intervention["at"], 100.0)

    def test_second_dump_same_generation_and_cooldown_refused(self):
        gate = DumpGate(cooldown_s=20)
        self.assertTrue(gate.allow_dump(
            DumpContext(foreground_generation=7), now=0).allowed)
        second = gate.allow_dump(
            DumpContext(foreground_generation=7), now=30)
        self.assertEqual(second.reason, "foreground_generation_already_probed")
        cooldown = gate.allow_dump(
            DumpContext(foreground_generation=8), now=10)
        self.assertEqual(cooldown.reason, "cooldown")
        self.assertEqual(len(gate.interventions), 3)

    def test_idle_separated_from_churn(self):
        result = classify_accessibility_stability(
            [
                {"at": 10, "kind": "unbind"},
                {"at": 12.2, "kind": "reconnect", "gap_s": 2.2},
                {"at": 100, "kind": "unbind"},
            ],
            dump_times=[10, 50],
        )
        self.assertEqual(result["idle_unbinds"], 1)
        self.assertEqual(result["churn_unbinds_after_dump"], 1)
        self.assertEqual(result["reconnect_gaps_s"], [2.2])


class AffirmationTest(unittest.TestCase):
    def test_uuid_unique_and_executed_once(self):
        ledger = AffirmationLedger()
        ids = {
            ledger.create("Pilih", [executable_option()], now=0, ttl_s=60).id
            for _ in range(1000)
        }
        self.assertEqual(len(ids), 1000)
        record = ledger.create("Pilih", [executable_option()], now=0, ttl_s=60)
        calls = []
        chosen = ledger.choose(
            record.id, "Buka Aplikasi", now=1,
            current_screen={"package": "com.android.settings"},
            execute=lambda option: calls.append(option.label) or "done")
        self.assertEqual(chosen.status, "executed")
        again = ledger.choose(
            record.id, "Buka Aplikasi", now=2,
            current_screen={"package": "com.android.settings"},
            execute=lambda option: calls.append("again") or "done")
        self.assertEqual(again.status, "executed")
        self.assertEqual(calls, ["Buka Aplikasi"])

    def test_timeout_and_late_answer_never_execute(self):
        ledger = AffirmationLedger()
        calls = []
        timed = ledger.create("Pilih", [executable_option()], now=0, ttl_s=5)
        self.assertEqual(ledger.expire(timed.id, now=6).status, "timed_out")
        late = ledger.create("Pilih", [executable_option()], now=0, ttl_s=5)
        result = ledger.choose(
            late.id, "Buka Aplikasi", now=6,
            current_screen={"package": "com.android.settings"},
            execute=lambda option: calls.append(option) or "done")
        self.assertEqual(result.status, "answered_late")
        self.assertEqual(calls, [])

    def test_screen_rechecked_at_execution_and_answer_only(self):
        ledger = AffirmationLedger()
        calls = []
        record = ledger.create("Pilih", [executable_option()], now=0, ttl_s=60)
        refused = ledger.choose(
            record.id, "Buka Aplikasi", now=1,
            current_screen={"package": "com.example.other"},
            execute=lambda option: calls.append(option) or "done")
        self.assertEqual(refused.status, "refused_no_effect")
        self.assertEqual(calls, [])

        answer = ledger.create(
            "Lanjut?",
            [AffirmationOption(label="Nanti saja", answer_only=True)],
            now=0, ttl_s=60)
        self.assertEqual(
            ledger.choose(answer.id, "Nanti saja", now=1).status, "answered")

    def test_kill_switch_cancels_pending(self):
        ledger = AffirmationLedger()
        record = ledger.create("Pilih", [executable_option()], now=0, ttl_s=60)
        cancelled = ledger.cancel_all_pending(now=1)
        self.assertEqual([r.id for r in cancelled], [record.id])
        self.assertEqual(record.status, "cancelled")

    def test_running_after_restart_is_failed_unknown_effect(self):
        ledger = AffirmationLedger()
        record = ledger.create("Pilih", [executable_option()], now=0, ttl_s=60)

        def crash(_option):
            raise RuntimeError("boom")

        failed = ledger.choose(
            record.id, "Buka Aplikasi", now=1,
            current_screen={"package": "com.android.settings"},
            execute=crash)
        self.assertEqual(failed.status, "failed_unknown_effect")

        running_events = [dict(event) for event in ledger.events]
        running_events[-1] = {
            "type": "affirmation_running",
            "at": 1,
            "record": {**record.public(), "status": "running",
                       "finished_at": None},
        }
        recovered = AffirmationLedger.recover(running_events, now=2)
        self.assertEqual(recovered.records[record.id].status,
                         "failed_unknown_effect")


class RecordingDisplayTest(unittest.TestCase):
    def test_golden_vectors_and_priority(self):
        for case in VECTORS["recording_display"]:
            with self.subTest(case["name"]):
                display = recording_display(RecordingSignals(**case["signals"]))
                self.assertEqual(display.label, case["label"])
                self.assertEqual(display.capturing, case["capturing"])

    def test_contradictory_signal_never_recording(self):
        display = recording_display(
            RecordingSignals(active=True, contradictory=True))
        self.assertEqual(display.label, "Stopped")
        self.assertEqual(display.gap_reason, "unknown_signal")


class ShadowAndActionTest(unittest.TestCase):
    def test_shadow_golden_vectors_never_executed(self):
        for case in VECTORS["shadow"]:
            with self.subTest(case["name"]):
                decision = evaluate_shadow(
                    case["kind"], evidence_strong=case["evidence_strong"],
                    screen_matches=case["screen_matches"])
                self.assertEqual(decision.status, case["status"])
                self.assertFalse(decision.executed)

    def test_wrong_screen_escalates_and_global_key_distinguished(self):
        wrong = check_action(
            "tap", evidence_strong=True, screen_matches=False)
        self.assertEqual((wrong.allowed, wrong.status), (False, "escalate"))
        global_key = check_action(
            "key", evidence_strong=False, screen_matches=False)
        self.assertTrue(global_key.allowed)
        killed = check_action(
            "key", evidence_strong=False, kill_switch=True)
        self.assertFalse(killed.allowed)


class RedactionAndCaptureTest(unittest.TestCase):
    def test_notification_allowlist_drops_body_and_codes(self):
        raw = {
            "package": "com.android.settings",
            "category": "otp 123456",
            "title": "Kode 123456",
            "text": "token abcdefghijklmnopqrstuvwxyz",
            "posted_at": 123,
        }
        redacted = redact_notification(
            raw, allowed_packages={"com.android.settings"})
        self.assertNotIn("title", redacted)
        self.assertNotIn("text", redacted)
        self.assertNotIn("123456", json.dumps(redacted))

        other = redact_notification(
            {"package": "com.example.secret", "text": "123456"},
            allowed_packages={"com.android.settings"})
        self.assertEqual(other, {"package": "not_allowed", "redacted": True})

    def test_diagnosis_allowlist_rejects_unknown_keys(self):
        self.assertEqual(
            validate_diagnosis({"generation": 3, "cause": "unbind_while_enabled"}),
            {"generation": 3, "cause": "unbind_while_enabled"})
        with self.assertRaises(ValueError):
            validate_diagnosis({"screen_text": "secret"})

    def test_capture_default_no_full_screenshot(self):
        self.assertFalse(capture_plan()["full_screenshot"])
        with self.assertRaises(ValueError):
            capture_plan(full_screenshot_opt_in=True)
        plan = capture_plan(
            full_screenshot_opt_in=True, keyframe_reason="storyboard")
        self.assertTrue(plan["full_screenshot"])
        self.assertTrue(plan["record_opt_in"])



class IntegrationTest(unittest.TestCase):
    def test_dump_runner_not_called_when_refused(self):
        from uiautomator_probe import run_uiautomator_dump

        calls = []
        result = run_uiautomator_dump(
            lambda argv: calls.append(argv) or "<hierarchy />",
            DumpGate(cooldown_s=0),
            DumpContext(recording_active=True),
            now=10, screen_w=720, screen_h=1600)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "recording_active")
        self.assertEqual(calls, [])

    def test_dump_command_has_one_call_site(self):
        root = Path(__file__).parent
        hits = []
        for path in root.glob("*.py"):
            if path.name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8")
            if re.search(r"['\"]uiautomator['\"]\s*,\s*['\"]dump['\"]"
                         r"|['\"]uiautomator dump", text):
                hits.append(path.name)
        self.assertEqual(hits, ["uiautomator_probe.py"])

    def test_event_log_redacts_notification_and_diagnosis(self):
        import tempfile
        from daemon import EventLog

        with tempfile.TemporaryDirectory() as tmp:
            log = EventLog(Path(tmp) / "events.jsonl")
            try:
                event = log.append(
                    "bridge_notice",
                    notification={
                        "package": "com.android.settings",
                        "title": "Kode 123456",
                        "text": "token rahasia",
                    },
                    notification_allowed_packages={"com.android.settings"},
                    diagnosis={"screen_text": "secret"},
                )
            finally:
                log.close()
            dumped = json.dumps(event)
            self.assertNotIn("123456", dumped)
            self.assertNotIn("secret", dumped)
            self.assertEqual(event["diagnosis"]["reason"],
                             "diagnosis_schema_rejected")

    def test_android_adapter_kill_switch_and_global_key(self):
        from android_adapter import (ActionSpec, AndroidAdapter,
                                     LatestFrameBuffer)
        from kernel import Action, FakeClock
        from perception import Classifier, Frame, StateTemplate

        frame = Frame(80, 120, bytes([30]) * (80 * 120))
        classifier = Classifier([
            StateTemplate.from_frame("home", frame, {"all": (0, 0, 80, 40)}),
        ])
        calls = []

        class Runner:
            def run(self, argv):
                calls.append(argv)
                return 0, ""

        frames = LatestFrameBuffer()
        clock = FakeClock()
        adapter = AndroidAdapter(
            classifier=classifier, frames=frames,
            runner=Runner(),
            actions={"press_back": ActionSpec(
                "key", keycode="KEYCODE_BACK")},
            screen_size=(720, 1080), clock=clock, kill_switch=True)
        refused = adapter.act(Action("press_back", rule_state="home"))
        self.assertFalse(refused.ok)
        self.assertEqual(calls, [])

        adapter.kill_switch = False
        # Tanpa frame segar/state cocok, Back global tetap ditolak.
        blind = adapter.act(Action("press_back", rule_state="home"))
        self.assertFalse(blind.ok)
        self.assertEqual(calls, [])
        frames.put(frame, clock.now())
        adapter.observe()
        clock.advance(0.05)
        frames.put(frame, clock.now())
        self.assertEqual(adapter.observe().state, "home")
        allowed = adapter.act(Action("press_back", rule_state="home"))
        self.assertTrue(allowed.ok)
        self.assertEqual(calls, [("keyevent", "KEYCODE_BACK")])

    def test_action_and_redaction_golden_vectors(self):
        for case in VECTORS["action_gate"]:
            with self.subTest(case["name"]):
                decision = check_action(
                    case["kind"], evidence_strong=case["evidence_strong"],
                    screen_matches=case["screen_matches"],
                    kill_switch=case["kill_switch"])
                self.assertEqual(decision.allowed, case["allowed"])
                self.assertEqual(decision.status, case["status"])
        redaction = VECTORS["redaction"]
        out = redact_notification(
            redaction["notification_input"],
            allowed_packages={redaction["notification_allowed_package"]})
        for key in redaction["notification_forbidden_keys"]:
            self.assertNotIn(key, out)
        self.assertEqual(validate_diagnosis(redaction["diagnosis_valid"]),
                         redaction["diagnosis_valid"])
        with self.assertRaises(ValueError):
            validate_diagnosis(redaction["diagnosis_invalid"])

    def test_dump_trailer_and_failure_keep_intervention(self):
        from uiautomator_probe import run_uiautomator_dump

        xml = ('<?xml version="1.0" ?><hierarchy rotation="0">'
               '<node text="Settings" clickable="true" '
               'bounds="[0,0][720,100]" class="android.widget.TextView" />'
               '</hierarchy>\nUI hierchary dumped to: /dev/tty\n')
        result = run_uiautomator_dump(
            lambda argv: xml, DumpGate(cooldown_s=0), DumpContext(),
            now=1, screen_w=720, screen_h=1600)
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["safe"], 1)

        failed = run_uiautomator_dump(
            lambda argv: "not xml", DumpGate(cooldown_s=0), DumpContext(),
            now=2, screen_w=720, screen_h=1600)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["reason"], "dump_failed")
        self.assertIn("intervention", failed)

    def test_event_log_sink_round_trip_recover(self):
        import tempfile
        from daemon import EventLog

        with tempfile.TemporaryDirectory() as tmp:
            log = EventLog(Path(tmp) / "events.jsonl")
            try:
                ledger = AffirmationLedger(event_sink=event_log_sink(log))
                record = ledger.create(
                    "Pilih", [executable_option()], now=0, ttl_s=60)
                ledger.choose(
                    record.id, "Buka Aplikasi", now=1,
                    current_screen={"package": "com.android.settings"},
                    execute=lambda option: "done")
                events = list(log.ring)
            finally:
                log.close()
            recovered = AffirmationLedger.recover(events, now=2)
            self.assertEqual(recovered.records[record.id].status, "executed")


if __name__ == "__main__":
    unittest.main()
