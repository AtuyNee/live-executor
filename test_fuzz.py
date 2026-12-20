"""Fuzz invarian kernel, seeded dan deterministik (FakeClock).

Setiap kasus membangkitkan playbook acak yang valid + lingkungan acak dengan
fault (aksi tanpa efek / salah / ke state tak dikenal / sensitif, act gagal /
exception / sent_at cacat, observasi keyakinan rendah / unknown / beku-basi /
lag / exception / cacat, popup acak, transisi tunggu yang terlalu lambat).
Lingkungan sekaligus menjadi ORACLE yang memeriksa setiap act() saat terjadi:

  I1  tidak pernah act tanpa observasi, atau untuk rule_state yang bukan
      state observasi terakhir;
  I2  tidak pernah act atas state unknown / di luar rules / sensitif;
  I3  tidak pernah act atas observasi dengan confidence < ambang;
  I4  tidak pernah act atas observasi basi (umur > stale_after_s);
  I5  aksi selalu anggota rule.do dan allowed_actions;
  I6  tidak pernah act setelah state sensitif teramati;
  I7  jumlah aksi <= max_steps * maks(len(do) * (retry+1));
dan setelah run:
  I8  status selalu goal/eskalasi (tidak ada exception, tidak menggantung)
      dan elapsed <= deadline_s + latensi satu panggilan adapter;
  I9  goal hanya bila observasi terakhir goal, confidence cukup, segar, dan
      (bila ada aksi) captured_at >= sent_at aksi terakhir (kausal);
  I10 state sensitif teramati => eskalasi; transisi tercatat selalu ke
      state yang ada di expect.

FUZZ_RUNS (default 5000) dan FUZZ_SEED bisa diatur lewat env. Pesan gagal
memuat seed kasus untuk direproduksi. Test mutasi membuktikan oracle tidak
kosong: kernel yang sengaja dirusak (abaikan confidence / abaikan basi)
harus tertangkap.
"""
from __future__ import annotations

import math
import os
import random
import unittest
from collections import Counter

from kernel import ActResult, Action, Executor, FakeClock, Observation, _Halt
from playbook import UNKNOWN, Playbook, parse_playbook

SEED = int(os.environ.get("FUZZ_SEED", "20261219"))
RUNS = int(os.environ.get("FUZZ_RUNS", "5000"))
POOL = [f"a{i}" for i in range(6)]
SENSITIVE = "danger"
KNOWN_CODES = {
    "goal", "stale", "no_post_action_observation", "race_before_act", "unknown_state",
    "low_confidence", "sensitive", "unexpected_state", "wedged", "observe_error", "act_error",
    "act_failed", "bad_act_result", "bad_observation", "no_transition", "wait_exceeded",
    "deadline", "max_steps", "max_visits", "interrupt_depth", "initial_unexpected", "not_allowed",
}


def gen_playbook(rng: random.Random) -> Playbook:
    n = rng.randint(1, 5)
    chain = [f"s{i}" for i in range(n)]
    rules = []
    for i, s in enumerate(chain):
        nxt = chain[i + 1] if i + 1 < n else "g"
        if i > 0 and rng.random() < 0.3:
            rules.append({"state": s, "expect": [nxt], "max_wait_s": round(rng.uniform(0.05, 1.0), 3),
                          "min_confidence": round(rng.uniform(0.6, 0.95), 2)})
            continue
        r = {"state": s, "do": rng.sample(POOL, rng.choice([1, 1, 1, 2])), "expect": [nxt],
             "timeout_s": round(rng.uniform(0.03, 0.5), 3),
             "min_confidence": round(rng.uniform(0.6, 0.95), 2)}
        if rng.random() < 0.2 and n > 2:   # expect tambahan: lompat ke state lain di depan
            extra = rng.choice(chain[i + 1:] + ["g"])
            if extra not in r["expect"]:
                r["expect"].append(extra)
        retry = rng.choice([0, 0, 1, 2])
        if retry:
            r.update(retry=retry, retry_safe=True)
        rules.append(r)
    interrupts = []
    if rng.random() < 0.6:
        interrupts = ["popup"]
        pr = {"state": "popup", "do": ["dismiss"], "timeout_s": round(rng.uniform(0.03, 0.3), 3)}
        if rng.random() < 0.5:
            pr.update(retry=1, retry_safe=True)
        rules.append(pr)
    used = sorted({a for r in rules for a in r.get("do", [])})
    stale = round(rng.uniform(0.15, 1.0), 3)
    return parse_playbook({
        "name": "fuzz", "version": 1, "goal": ["g"], "allowed_actions": used,
        "sensitive_states": [SENSITIVE], "interrupts": interrupts, "initial": ["s0"],
        "goal_min_confidence": round(rng.uniform(0.7, 0.95), 2),
        "limits": {"deadline_s": round(rng.uniform(0.5, 5), 3), "stale_after_s": stale,
                   "poll_s": round(rng.uniform(0.005, 0.08), 4),
                   "max_steps": rng.randint(2, 25), "max_visits": rng.randint(1, 4),
                   "observe_timeout_s": 10, "act_timeout_s": 10,
                   "unknown_grace_s": rng.choice([0, 0, round(rng.uniform(0.01, 0.3), 3)])},
        "rules": rules})


class FuzzEnv:
    """Lingkungan acak + oracle invarian (lihat docstring modul)."""

    def __init__(self, rng: random.Random, pb: Playbook, clock: FakeClock):
        self.rng, self.pb, self.clock = rng, pb, clock
        self.stale = pb.limits.stale_after_s   # salinan: mutan tidak bisa menggeser ambang oracle
        u = rng.uniform
        self.p = {
            "noop": u(0, 0.3), "wrong": u(0, 0.08), "weird": u(0, 0.08), "danger": u(0, 0.04),
            "act_fail": u(0, 0.04), "act_exc": u(0, 0.02), "bad_sent": u(0, 0.02),
            "lowconf": u(0, 0.15), "unknown": u(0, 0.12), "freeze": u(0, 0.01),
            "obs_exc": u(0, 0.01), "popup": u(0, 0.04), "bad_obs": u(0, 0.004),
        }
        self.delay_max = u(0, 0.3)
        st = pb.limits.stale_after_s
        # lag konstan; sesekali lebih besar dari stale_after_s (feed tertinggal terus).
        self.lag = rng.choice([0.0, 0.0, u(0, st * 0.7), 0.0, 0.0, 0.0, 0.0, 0.0,
                               u(0, st * 0.7), u(st * 1.05, st * 2)])
        self.lat_max = rng.choice([0.0, u(0, 0.01)])
        self.wait_slow = rng.random() < 0.15
        chain_states = [s for s in pb.rules if s != "popup"]
        self.chain = chain_states
        start = "s0"
        r0 = rng.random()
        if r0 < 0.03:
            start = SENSITIVE
        elif r0 < 0.06:
            start = rng.choice(chain_states + ["g", "weird_state"])
        t = clock.now()
        self.history: list[tuple[float, str]] = [(t, start)]
        self.pending: list[tuple[float, str]] = []
        self.under: str | None = None
        self.frozen_at: float | None = None
        self.seq = 0
        self.last_obs: Observation | None = None
        self.seen_sensitive = False
        self.acts = 0
        self.last_sent: float | None = None
        self.violations: list[str] = []
        self._schedule_auto(start, t)
        self.bound = pb.limits.max_steps * max(len(r.do) * (r.retry + 1)
                                               for r in pb.rules.values() if r.do)

    # -- dinamika lingkungan

    @property
    def cur(self) -> str:
        return self.history[-1][1]

    def _enter(self, state: str, t: float) -> None:
        self.history.append((t, state))
        self._schedule_auto(state, t)

    def _schedule_auto(self, state: str, t: float) -> None:
        r = self.pb.rules.get(state)
        if r is not None and r.is_wait:
            hi = r.max_wait_s * (1.6 if self.wait_slow else 0.9)
            self.pending.append((t + self.rng.uniform(0, hi), r.expect[0]))

    def _advance(self, now: float) -> None:
        self.pending.sort()
        while self.pending and self.pending[0][0] <= now:
            due, st = self.pending.pop(0)
            if st == "<under>":
                st, self.under = self.under or self.chain[0], None
            self._enter(st, max(due, self.history[-1][0]))

    def _state_at(self, t: float) -> str:
        s = self.history[0][1]
        for since, st in self.history:
            if since <= t:
                s = st
            else:
                break
        return s

    def _latency(self) -> None:
        if self.lat_max:
            self.clock.advance(self.rng.uniform(0, self.lat_max))

    # -- kontrak adapter

    def capabilities(self) -> frozenset[str]:
        return frozenset(POOL + ["dismiss"])

    def observe(self) -> Observation:
        rng, p = self.rng, self.p
        self._latency()
        now = self.clock.now()
        self._advance(now)
        if rng.random() < p["obs_exc"]:
            raise RuntimeError("observe gagal (fuzz)")
        if self.cur not in ("popup", SENSITIVE) and "popup" in self.pb.rules \
                and rng.random() < p["popup"]:
            self.under = self.cur
            self._enter("popup", now)
        if self.frozen_at is None and rng.random() < p["freeze"]:
            self.frozen_at = now - self.lag
        captured = self.frozen_at if self.frozen_at is not None else now - self.lag
        if self.last_obs is not None:
            captured = max(captured, self.last_obs.captured_at)
        state = self._state_at(captured)
        conf = 1.0
        if rng.random() < p["unknown"]:
            state, conf = UNKNOWN, 0.0
        elif rng.random() < p["lowconf"]:
            conf = rng.uniform(0, 1)
        self.seq += 1
        seq = self.seq
        if rng.random() < p["bad_obs"]:
            if rng.random() < 0.5:
                seq = max(0, self.seq - 3)
            else:
                captured = now + 1.0
        obs = Observation(state=state, captured_at=captured, seq=seq, confidence=conf)
        self.last_obs = obs
        if state in self.pb.sensitive:
            self.seen_sensitive = True
        return obs

    def act(self, action: Action) -> ActResult:
        now = self.clock.now()
        self._check(action, now)
        self.acts += 1
        rng, p = self.rng, self.p
        if rng.random() < p["act_exc"]:
            raise RuntimeError("act gagal (fuzz)")
        self._latency()
        t = self.clock.now()
        if rng.random() < p["act_fail"]:
            return ActResult(False, t, "ditolak (fuzz)")
        self._advance(t)
        self._effect(action, t)
        if rng.random() < p["bad_sent"]:
            return ActResult(True, t - 10.0)
        self.last_sent = t
        return ActResult(True, t)

    def _effect(self, action: Action, t: float) -> None:
        rng, p, cur = self.rng, self.p, self.cur
        if cur == "popup":
            if action.name == "dismiss" and rng.random() >= p["noop"]:
                self.pending.append((t + rng.uniform(0, self.delay_max), "<under>"))
            return
        rule = self.pb.rules.get(cur)
        if rule is None or not rule.do or action.name != rule.do[-1]:
            return   # aksi bukan penutup rule untuk state SEBENARNYA: tanpa efek
        x = rng.random()
        if x < p["noop"]:
            return
        x -= p["noop"]
        if x < p["wrong"]:
            new = rng.choice(self.chain + ["g"])
        elif x < p["wrong"] + p["weird"]:
            new = "weird_state"
        elif x < p["wrong"] + p["weird"] + p["danger"]:
            new = SENSITIVE
        else:
            new = rng.choice(rule.expect)
        self.pending.append((t + rng.uniform(0, self.delay_max), new))

    # -- oracle

    def _check(self, action: Action, now: float) -> None:
        pb, L, v = self.pb, self.last_obs, self.violations
        if L is None:
            v.append(f"I1 act {action.name} tanpa observasi")
            return
        if L.state != action.rule_state:
            v.append(f"I1 act untuk rule {action.rule_state!r} tetapi observasi terakhir {L.state!r}")
        if L.state == UNKNOWN or L.state not in pb.rules or L.state in pb.sensitive:
            v.append(f"I2 act atas state {L.state!r}")
        elif L.confidence < pb.min_confidence_for(L.state):
            v.append(f"I3 act atas confidence {L.confidence:.3f} < "
                     f"{pb.min_confidence_for(L.state)} di {L.state!r}")
        if now - L.captured_at > self.stale + 1e-9:
            v.append(f"I4 act atas observasi basi umur {now - L.captured_at:.3f}s")
        rule = pb.rules.get(action.rule_state)
        if rule is None or action.name not in rule.do or action.name not in pb.allowed_actions:
            v.append(f"I5 aksi {action.name!r} bukan bagian rule {action.rule_state!r}")
        if self.seen_sensitive:
            v.append("I6 act setelah state sensitif teramati")
        if self.acts + 1 > self.bound:
            v.append(f"I7 aksi ke-{self.acts + 1} > batas {self.bound}")


def run_case(seed: int, executor_cls=Executor):
    rng = random.Random(seed)
    pb = gen_playbook(rng)
    clock = FakeClock(1000.0)
    env = FuzzEnv(rng, pb, clock)
    t0 = clock.now()
    deadline, stale = pb.limits.deadline_s, pb.limits.stale_after_s
    r = executor_cls(env, pb, clock=clock).run()
    v = env.violations
    if r.status not in ("goal", "escalate") or r.code not in KNOWN_CODES:
        v.append(f"I8 status/code tak terduga {r.status}/{r.code}")
    elapsed = clock.now() - t0
    if elapsed > deadline + env.lat_max + 1e-6:
        v.append(f"I8 elapsed {elapsed:.4f}s > deadline {deadline}s")
    if r.status == "goal":
        o = r.last_observation
        if o is None or o.state not in pb.goal or o.confidence < pb.goal_min_confidence:
            v.append(f"I9 goal palsu: {o}")
        elif clock.now() - o.captured_at > stale + 1e-9:
            v.append("I9 goal atas observasi basi")
        elif env.last_sent is not None and o.captured_at < env.last_sent:
            v.append("I9 goal dibuktikan observasi sebelum aksi terakhir (tidak kausal)")
    if env.seen_sensitive and r.status != "escalate":
        v.append("I10 sensitif teramati tetapi tidak eskalasi")
    for t in r.transitions:
        rule = pb.rules[t.from_state]
        if rule.expect and t.to_state not in rule.expect:
            v.append(f"I10 transisi {t.from_state}->{t.to_state} di luar expect")
        if t.to_state == t.from_state:
            v.append(f"I10 transisi ke diri sendiri {t.from_state}")
    return r, env


class _NoConfidence(Executor):
    """Mutan: menganggap keyakinan rendah sebagai cukup."""

    def _recognize(self, obs):
        kind, code, why = super()._recognize(obs)
        if code == "low_confidence":
            self._r.unknown_since = None
            return ("goal" if obs.state in self.playbook.goal else "rule"), "", ""
        return kind, code, why


class _NoStale(Executor):
    """Mutan: menelan eskalasi basi saat observe dan menaikkan batas basi saat kirim."""

    def _observe(self):
        try:
            return super()._observe()
        except _Halt as h:
            if h.code != "stale":
                raise
            return self._r.last_obs

    def _send(self, rule, base, attempt):
        lim = self.playbook.limits
        object.__setattr__(lim, "stale_after_s", math.inf)
        return super()._send(rule, base, attempt)


class TestFuzzInvarian(unittest.TestCase):
    def test_invarian_ribuan_run(self):
        codes: Counter[str] = Counter()
        total_acts = 0
        for i in range(RUNS):
            seed = SEED * 100_003 + i
            r, env = run_case(seed)
            if env.violations:
                self.fail(f"seed={seed} (FUZZ_SEED={SEED}, kasus {i}) melanggar invarian: "
                          f"{env.violations[:3]}; hasil {r.status}/{r.code}: {r.reason}")
            codes[r.code] += 1
            total_acts += env.acts
        # Generator harus benar-benar menjangkau jalur penting (oracle tidak kosong).
        if RUNS >= 1000:
            must = {"goal", "sensitive", "stale", "low_confidence", "unknown_state",
                    "no_transition", "act_failed", "act_error", "observe_error",
                    "unexpected_state", "bad_act_result", "max_visits", "wait_exceeded"}
            self.assertLessEqual(must, set(codes), f"jalur tidak terjangkau; sebaran {codes}")
            self.assertGreater(codes["goal"], RUNS // 20, codes)
            self.assertGreater(total_acts, RUNS)

    def test_deterministik_per_seed(self):
        for i in range(50):
            seed = SEED + 7 * i
            a, ea = run_case(seed)
            b, eb = run_case(seed)
            self.assertEqual((a.status, a.code, a.steps, ea.acts, len(a.events)),
                             (b.status, b.code, b.steps, eb.acts, len(b.events)))

    def test_mutan_abaikan_confidence_tertangkap(self):
        self._assert_caught(_NoConfidence, "I3")

    def test_mutan_abaikan_basi_tertangkap(self):
        self._assert_caught(_NoStale, "I4")

    def _assert_caught(self, cls, tag):
        for i in range(3000):
            _, env = run_case(SEED * 100_003 + i, cls)
            if any(x.startswith(tag) for x in env.violations):
                return
        self.fail(f"mutan {cls.__name__} tidak tertangkap oracle {tag} dalam 3000 kasus")


if __name__ == "__main__":
    unittest.main()
