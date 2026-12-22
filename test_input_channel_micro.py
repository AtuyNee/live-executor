"""Test offline kanal input persisten + micro-playbook (tanpa HP)."""
import io
import os
import unittest

from habit import HabitBook
from input_channel import (CircuitBreaker, InputChannelError,
                           PersistentAdbShell)
from micro_playbook import (MicroPlanError, MicroPlaybookRunner,
                            parse_micro_plan)
from navigator import Observation
from perception import Frame
from skeleton import Element, Screen, Skeleton


class FakeStdin(io.RawIOBase):
    def __init__(self, proc):
        self.proc = proc
        self.buf = b""

    def write(self, data):
        if self.proc.dead:
            raise BrokenPipeError("pipa putus")
        self.buf += data
        self.proc.on_write(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


class FakeStdout:
    """Pipe nyata agar select() bekerja seperti proses sungguhan."""

    def __init__(self):
        self.r, self.w = os.pipe()
        os.set_blocking(self.r, False)

    def fileno(self):
        return self.r

    def read1(self, n):
        try:
            return os.read(self.r, n)
        except BlockingIOError:
            return b""

    def feed(self, data: bytes):
        os.write(self.w, data)


class FakeProc:
    """Shell palsu: menjawab penanda echo seperti sh di HP."""

    def __init__(self, *, answer=True, rc=0, dead=False):
        self.answer, self.rc, self.dead = answer, rc, dead
        self.stdin = FakeStdin(self)
        self.stdout = FakeStdout()
        self.terminated = False

    def on_write(self, data: bytes):
        if not self.answer:
            return
        text = data.decode()
        marker = text.split("echo ")[1].split(":$?")[0]
        self.stdout.feed(f"{marker}:{self.rc}\n".encode())

    def poll(self):
        return 1 if self.dead else None

    def terminate(self):
        self.terminated = True
        self.dead = True


def make_shell(proc, **kw):
    return PersistentAdbShell("/bin/adb", "127.0.0.1:15556",
                              popen_factory=lambda argv: proc, **kw)


class TestPersistentShell(unittest.TestCase):
    def test_tap_ack_and_reuse_one_process(self):
        spawns = []
        proc = FakeProc()
        sh = PersistentAdbShell(
            "/bin/adb", "serial1",
            popen_factory=lambda a: spawns.append(a) or proc)
        r1 = sh.run_input(("tap", "360", "800"))
        r2 = sh.run_input(("keyevent", "KEYCODE_BACK"))
        self.assertTrue(r1.ok and r2.ok)
        self.assertEqual(r1.channel, "persistent")
        self.assertEqual(len(spawns), 1)  # satu proses untuk dua aksi
        self.assertIn(b"input tap 360 800", proc.stdin.buf)

    def test_token_allowlist(self):
        sh = make_shell(FakeProc())
        r = sh.run_input(("tap", "1;rm", "2"))
        self.assertEqual((r.ok, r.channel), (False, "rejected"))
        r = sh.run_input(("text", "halo"))
        self.assertEqual(r.channel, "rejected")

    def test_ack_timeout_no_fallback_no_retry(self):
        calls = []
        sh = make_shell(FakeProc(answer=False), timeout_s=0.2,
                        fallback=lambda a: calls.append(a) or (0, ""))
        r = sh.run_input(("tap", "1", "2"))
        self.assertFalse(r.ok)
        self.assertFalse(r.effect_known)
        self.assertEqual(calls, [])  # efek tak diketahui: jangan ulang

    def test_spawn_failure_falls_back(self):
        def boom(argv):
            raise OSError("tidak ada adb")
        sh = PersistentAdbShell("/bin/adb", "serial1",
                                popen_factory=boom,
                                fallback=lambda a: (0, ""))
        r = sh.run_input(("tap", "1", "2"))
        self.assertTrue(r.ok)
        self.assertEqual(r.channel, "fallback")

    def test_circuit_breaker_opens_and_half_open(self):
        now = [100.0]
        br = CircuitBreaker(failure_threshold=2, cooldown_s=5.0,
                            clock=lambda: now[0])
        proc = FakeProc(answer=False)
        sh = make_shell(proc, timeout_s=0.05, breaker=br,
                        clock=lambda: now[0],
                        fallback=lambda a: (0, ""))
        sh.run_input(("tap", "1", "2"))
        sh.run_input(("tap", "1", "2"))
        self.assertTrue(br.is_open)
        r = sh.run_input(("tap", "1", "2"))  # belum terkirim: fallback
        self.assertEqual(r.channel, "fallback")
        now[0] += 6.0
        self.assertTrue(br.allow())  # half-open

    def test_bad_config(self):
        with self.assertRaises(InputChannelError):
            PersistentAdbShell("adb", "serial1")
        with self.assertRaises(InputChannelError):
            PersistentAdbShell("/bin/adb", "serial;rm")


def make_skeleton():
    def el(eid, risk, function, expect, info=None):
        return Element(id=eid, rect=(0.1, 0.1, 0.2, 0.2), risk=risk,
                       function=function, info=info or {},
                       flow={"expect": list(expect)})
    return Skeleton(screens={
        "main": Screen("main", {
            "mail": el("mail", "safe", "navigate", ["mail"]),
            "pull": el("pull", "gated", "gacha", ["main"]),
            "ad_close": el("ad_close", "safe", "dismiss", ["main"],
                           {"ad": True}),
        }),
        "mail": Screen("mail", {
            "back": el("back", "safe", "navigate", ["main"]),
            "claim": el("claim", "reversible", "claim_free", ["mail"]),
        }),
        "other": Screen("other", {}),
    })


FRAME = Frame(4, 4, bytes(16))


def obs(state, t):
    return Observation(state=state, confidence=1.0, frame=FRAME,
                       captured_at=t)


class TestMicroPlan(unittest.TestCase):
    def setUp(self):
        self.skel = make_skeleton()

    def test_parse_ok(self):
        plan = parse_micro_plan(
            {"goal": "cek mail", "steps": [
                {"screen": "main", "element": "mail"},
                {"screen": "mail", "element": "back"}]}, self.skel)
        self.assertEqual(plan.route, [("main", "mail"), ("mail", "back")])
        self.assertEqual(plan.steps[0].mode, "fast")

    def test_gated_and_ad_rejected_whole(self):
        for eid in ("pull", "ad_close"):
            with self.assertRaises(MicroPlanError):
                parse_micro_plan({"steps": [
                    {"screen": "main", "element": eid}]}, self.skel)

    def test_unknown_element_and_disconnected_and_too_long(self):
        with self.assertRaises(MicroPlanError):
            parse_micro_plan({"steps": [
                {"screen": "main", "element": "nope"}]}, self.skel)
        with self.assertRaises(MicroPlanError):
            parse_micro_plan({"steps": [
                {"screen": "mail", "element": "back"},
                {"screen": "mail", "element": "back"}]}, self.skel)
        with self.assertRaises(MicroPlanError):
            parse_micro_plan({"steps": [
                {"screen": "main", "element": "mail"}] * 6}, self.skel)

    def test_run_goal(self):
        plan = parse_micro_plan({"goal": "mail", "steps": [
            {"screen": "main", "element": "mail"},
            {"screen": "mail", "element": "back"}]}, self.skel)
        states = iter(["main", "mail", "main"])
        clock = [0.0]
        taps = []

        def observe():
            clock[0] += 1.0
            return obs(next(states, "main"), clock[0])

        def tap(x, y):
            taps.append((x, y))
            return clock[0]

        runner = MicroPlaybookRunner(
            self.skel, HabitBook(),
            navigator_kwargs={"pipeline_latency_s": 0.0})
        res = runner.run(plan, observe, tap, clock=lambda: clock[0])
        self.assertEqual(res.status, "goal")
        self.assertEqual(len(taps), 2)

    def test_run_diverged_no_tap(self):
        plan = parse_micro_plan({"steps": [
            {"screen": "main", "element": "mail"}]}, self.skel)
        taps = []
        runner = MicroPlaybookRunner(self.skel, HabitBook())
        res = runner.run(plan, lambda: obs("other", 10.0),
                         lambda x, y: taps.append((x, y)) or 10.0,
                         clock=lambda: 10.0)
        self.assertEqual(res.status, "diverged")
        self.assertEqual(taps, [])


if __name__ == "__main__":
    unittest.main()
