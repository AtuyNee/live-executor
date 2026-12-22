"""Micro-playbook supervisor: rencana aman 3-5 langkah, jalan lokal.

Usulan Gemini yang diterima (22 Des 2026): saat layar belum dikenal,
Muse tidak dipanggil tiap tap. Supervisor memberi rencana pendek
sekali; perantara menjalankannya lokal lewat Navigator dan berhenti
mengeskalasi begitu transisi menyimpang dari prediksi.

Aturan keras (tidak dilemahkan oleh rencana siapa pun):
- Rencana divalidasi terhadap skeleton SEBELUM langkah pertama:
  elemen wajib ada, verification_mode != escalate (gated/forbidden/
  popup iklan tidak pernah masuk rencana otomatis), dan expect
  langkah wajib subset dari flow.expect elemen di skeleton.
  Rencana yang menyebut elemen gated ditolak utuh, bukan dipotong.
- 1-5 langkah (target 3-5; lebih panjang = playbook biasa, bukan
  micro). Langkah berurutan: screen langkah berikutnya wajib salah
  satu expect langkah sebelumnya, kecuali langkah pertama.
- Eksekusi memakai Navigator yang sama (buta = berhenti, kausalitas
  frame, presence/enabled, tier risiko). Modul ini hanya menambah
  deteksi penyimpangan: layar dikenal yang bukan screen langkah
  aktif, bukan expect langkah terakhir, dan bukan wait-state =
  divergensi -> berhenti + eskalasi, tanpa tap tambahan.
- Unknown transien ditoleransi Navigator sampai unknown_escalate_s;
  sesudah itu eskalasi seperti biasa.

parse_micro_plan menerima dict JSON dari supervisor/Muse:
  {"goal": "...", "steps": [{"screen": "main", "element": "mail"},
                             {"screen": "mail", "element": "back"}]}
expect diambil dari skeleton, tidak dipercaya dari JSON.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

from habit import HabitBook
from navigator import NavEvent, Navigator, Observation, verification_mode
from playbook import UNKNOWN
from skeleton import Skeleton

MAX_STEPS = 5


class MicroPlanError(ValueError):
    pass


@dataclass(frozen=True)
class MicroStep:
    screen: str
    element_id: str
    expect: tuple[str, ...]
    mode: str  # fast | light


@dataclass(frozen=True)
class MicroPlan:
    goal: str
    steps: tuple[MicroStep, ...]

    @property
    def route(self) -> list[tuple[str, str]]:
        return [(s.screen, s.element_id) for s in self.steps]


def parse_micro_plan(obj: object, skeleton: Skeleton) -> MicroPlan:
    if not isinstance(obj, Mapping):
        raise MicroPlanError("rencana wajib objek JSON")
    extra = set(obj) - {"goal", "steps"}
    if extra:
        raise MicroPlanError(f"kunci tidak dikenal: {sorted(extra)}")
    goal = obj.get("goal", "")
    if not isinstance(goal, str) or len(goal) > 200:
        raise MicroPlanError("goal wajib string <= 200 karakter")
    raw = obj.get("steps")
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_STEPS):
        raise MicroPlanError(f"steps wajib daftar 1-{MAX_STEPS} langkah")
    steps: list[MicroStep] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping) \
                or set(item) - {"screen", "element"} \
                or not isinstance(item.get("screen"), str) \
                or not isinstance(item.get("element"), str):
            raise MicroPlanError(
                f"langkah {i} wajib {{screen, element}} string")
        screen, element_id = item["screen"], item["element"]
        el = skeleton.element(screen, element_id)
        if el is None:
            raise MicroPlanError(
                f"langkah {i}: elemen {screen}/{element_id} "
                "tidak ada di skeleton (deny-by-default)")
        mode = verification_mode(el)
        if mode == "escalate":
            raise MicroPlanError(
                f"langkah {i}: elemen {screen}/{element_id} "
                f"berisiko {el.risk}/iklan; tidak boleh otomatis")
        if steps and screen not in steps[-1].expect:
            raise MicroPlanError(
                f"langkah {i}: screen {screen!r} bukan expect langkah "
                f"sebelumnya {steps[-1].expect}; rencana tidak nyambung")
        steps.append(MicroStep(screen, element_id, el.expect, mode))
    return MicroPlan(goal=goal, steps=tuple(steps))


@dataclass
class MicroResult:
    status: str  # goal | escalate | diverged | timeout
    events: list[NavEvent] = field(default_factory=list)
    detail: dict = field(default_factory=dict)


class MicroPlaybookRunner:
    """Jalankan MicroPlan lewat Navigator; berhenti saat menyimpang.

    observe() -> Observation | None; tap(x, y) -> sent_at monotonik.
    Keduanya disuntikkan; modul ini tidak menyentuh perangkat.
    """

    def __init__(self, skeleton: Skeleton, habits: HabitBook, *,
                 wait_states: frozenset = frozenset(),
                 navigator_kwargs: dict | None = None):
        self.skeleton, self.habits = skeleton, habits
        self.wait_states = wait_states
        self.navigator_kwargs = navigator_kwargs or {}

    def run(self, plan: MicroPlan, observe: Callable, tap: Callable, *,
            max_wall_s: float = 120.0,
            clock: Callable[[], float] = time.monotonic,
            sleep: Callable[[float], None] = lambda s: None,
            poll_s: float = 0.05) -> MicroResult:
        nav = Navigator(self.skeleton, self.habits,
                        wait_states=self.wait_states,
                        **self.navigator_kwargs)
        nav.set_route(plan.route)
        # Layar yang sah selama rencana: semua screen langkah, semua
        # expect, dan wait-state. Di luar itu (dikenal, yakin) =
        # divergensi.
        allowed = set(self.wait_states)
        for s in plan.steps:
            allowed.add(s.screen)
            allowed.update(s.expect)
        events: list[NavEvent] = []
        deadline = clock() + max_wall_s
        while True:
            now = clock()
            if now > deadline:
                return MicroResult("timeout", events,
                                   {"goal": plan.goal,
                                    "route_left": list(nav.route)})
            obs: Observation | None = observe()
            if obs is not None and obs.state not in (UNKNOWN,) \
                    and obs.state not in allowed \
                    and obs.confidence >= nav.min_confidence \
                    and nav._pending is None:
                # Layar dikenal di luar prediksi dan tidak sedang
                # menunggu verifikasi: berhenti sebelum tap apa pun.
                ev = NavEvent("escalate", {
                    "reason": "micro_diverged", "observed": obs.state,
                    "allowed": sorted(allowed), "goal": plan.goal,
                    "action_taken": None})
                events.append(ev)
                return MicroResult("diverged", events, ev.detail)
            ev = nav.step(obs, tap, now=now)
            events.append(ev)
            if ev.kind == "goal":
                return MicroResult("goal", events, {"goal": plan.goal})
            if ev.kind == "escalate":
                return MicroResult("escalate", events, ev.detail)
            sleep(poll_s)
