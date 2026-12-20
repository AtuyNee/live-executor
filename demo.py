"""Demo kernel perantara live: lima skenario simulasi, tanpa perangkat apa pun.

Semua skenario memakai playbooks/demo.json dan SimulatedAdapter (transisi
otomatis lewat `auto`, popup lewat `inject`) — tidak ada monkeypatch.

    python3 demo.py        # jam nyata, menampilkan log tiap skenario

Test memanggil fungsi skenario yang sama dengan FakeClock.
"""
from __future__ import annotations

from pathlib import Path

from adapters import SimulatedAdapter
from kernel import Clock, Executor, RealClock, RunResult
from playbook import Playbook, load_playbook

PLAYBOOK_PATH = Path(__file__).resolve().parent / "playbooks" / "demo.json"

ACTIONS = ("open_job", "fill_form", "submit", "dismiss_popup")
TRANSITIONS = {
    ("home", "open_job"): ("loading", 0.05),
    ("job_form", "submit"): ("submitting", 0.05),
    ("popup_notice", "dismiss_popup"): (SimulatedAdapter.PREVIOUS, 0.02),
}
AUTO = {"loading": ("job_form", 0.3), "submitting": ("done", 0.2)}


def load_demo_playbook() -> Playbook:
    return load_playbook(PLAYBOOK_PATH, capabilities=ACTIONS)


def make_sim(clock: Clock, transitions=None, **kw) -> SimulatedAdapter:
    return SimulatedAdapter("home", clock=clock,
                            transitions=TRANSITIONS if transitions is None else transitions,
                            auto=AUTO, capabilities=ACTIONS, **kw)


def _run(sim: SimulatedAdapter, clock: Clock) -> RunResult:
    return Executor(sim, load_demo_playbook(), clock=clock).run()


def scenario_happy(clock: Clock | None = None) -> tuple[RunResult, SimulatedAdapter]:
    """Jalur dikenal: kernel jalan sendiri sampai 'done'."""
    clock = clock or RealClock()
    sim = make_sim(clock)
    return _run(sim, clock), sim


def scenario_popup(clock: Clock | None = None) -> tuple[RunResult, SimulatedAdapter]:
    """Popup dikenal muncul saat loading: ditutup sebagai interrupt, lalu lanjut."""
    clock = clock or RealClock()
    sim = make_sim(clock)
    sim.inject("popup_notice", at=clock.now() + 0.15)
    return _run(sim, clock), sim


def scenario_unknown(clock: Clock | None = None) -> tuple[RunResult, SimulatedAdapter]:
    """Popup tak dikenal: berhenti dan eskalasi, tidak menebak."""
    clock = clock or RealClock()
    sim = make_sim(clock)
    sim.inject("popup_promo_baru", at=clock.now() + 0.15)
    return _run(sim, clock), sim


def scenario_sensitive(clock: Clock | None = None) -> tuple[RunResult, SimulatedAdapter]:
    """Setelah submit muncul session_expired (sensitif): eskalasi ke supervisor."""
    clock = clock or RealClock()
    tr = dict(TRANSITIONS)
    tr[("job_form", "submit")] = ("session_expired", 0.05)
    sim = make_sim(clock, transitions=tr)
    return _run(sim, clock), sim


def scenario_noop(clock: Clock | None = None) -> tuple[RunResult, SimulatedAdapter]:
    """Aksi tidak berefek: retry terbatas (retry_safe) lalu eskalasi."""
    clock = clock or RealClock()
    tr = {k: v for k, v in TRANSITIONS.items() if k != ("home", "open_job")}
    sim = make_sim(clock, transitions=tr)
    return _run(sim, clock), sim


SCENARIOS = [
    ("1: jalur dikenal, kernel jalan sendiri", scenario_happy),
    ("2: popup dikenal saat loading (interrupt)", scenario_popup),
    ("3: popup tak dikenal -> eskalasi", scenario_unknown),
    ("4: state sensitif -> eskalasi", scenario_sensitive),
    ("5: aksi tanpa efek -> retry lalu eskalasi", scenario_noop),
]


if __name__ == "__main__":
    for title, fn in SCENARIOS:
        print(f"\n=== SKENARIO {title} ===")
        result, sim = fn()
        for line in result.log_lines():
            print("  " + line)
        print(f"  hasil: {result.status} [{result.code}] {result.reason}")
        print(f"  aksi terkirim: {sim.actions_taken} | transisi: {len(result.transitions)}"
              f" | observasi: {result.observations} | waktu: {result.elapsed_s:.3f}s")
