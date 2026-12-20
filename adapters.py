"""Adapter lingkungan untuk kernel perantara live.

Kontrak (lihat kernel.Adapter):
- capabilities() -> frozenset nama aksi yang SANGGUP dijalankan adapter.
  Executor menolak playbook yang memakai aksi di luar ini.
- observe() -> Observation(state, captured_at, seq, confidence, facts, detail).
  captured_at = waktu data ditangkap menurut jam yang sama dengan kernel.
- act(Action) -> ActResult(ok, sent_at, detail). Aksi di luar allowlist
  adapter WAJIB ditolak (ok=False) tanpa efek apa pun.

Adapter tidak mengambil keputusan tingkat tinggi. Adapter nyata (Android/
scrcpy, browser, desktop, API/CLI) belum ada di tahap 1; yang ada hanya
SimulatedAdapter untuk membuktikan kernel tanpa menyentuh perangkat apa pun.
"""
from __future__ import annotations

import heapq
import threading
from typing import Any, Iterable, Mapping

from kernel import Action, ActResult, Clock, Observation, RealClock


class SimulatedAdapter:
    """Lingkungan simulasi deterministik (dengan FakeClock) / real-time (RealClock).

    transitions : {(state, aksi): (state_baru, jeda_s)} — efek aksi bila dikirim
                  saat state sedang `state`. State "*" = berlaku di state mana pun.
                  state_baru = SimulatedAdapter.PREVIOUS berarti kembali ke state
                  sebelum state saat ini (mis. menutup popup).
    auto        : {state: (state_baru, setelah_s)} — transisi otomatis setelah
                  berada di `state` selama setelah_s (mis. loading selesai).
    allowed_actions : allowlist adapter; None = semua capabilities.
    capabilities    : default = semua aksi yang muncul di transitions.
    confidence  : {state: confidence} untuk mensimulasikan perception ragu.
    frame_lag_s : umur frame; observe() melaporkan state pada (now - lag) dengan
                  captured_at jujur = now - lag.
    Peristiwa luar (popup muncul sendiri) disuntik dengan inject().
    """

    PREVIOUS = "<sebelumnya>"

    def __init__(self, initial_state: str, *, clock: Clock | None = None,
                 transitions: Mapping[tuple[str, str], tuple[str, float]] | None = None,
                 auto: Mapping[str, tuple[str, float]] | None = None,
                 allowed_actions: Iterable[str] | None = None,
                 capabilities: Iterable[str] | None = None,
                 confidence: Mapping[str, float] | None = None,
                 frame_lag_s: float = 0.0,
                 facts: Mapping[str, Any] | None = None):
        self.clock: Clock = clock or RealClock()
        self.transitions = dict(transitions or {})
        self.auto = dict(auto or {})
        for st, (_, after) in self.auto.items():
            if not after > 0:
                raise ValueError(f"auto[{st!r}]: setelah_s wajib > 0")
        caps = capabilities if capabilities is not None else {a for _, a in self.transitions}
        self._caps = frozenset(caps)
        self.allowed = frozenset(allowed_actions) if allowed_actions is not None else self._caps
        self.confidence = dict(confidence or {})
        self.frame_lag_s = float(frame_lag_s)
        self.facts = dict(facts or {})
        self._lock = threading.Lock()
        self._history: list[tuple[float, str]] = [(self.clock.now(), initial_state)]
        self._pending: list[tuple[float, int, str]] = []
        self._n = 0
        self._seq = 0
        self.actions_taken: list[str] = []          # aksi yang diterima & dijalankan
        self.act_log: list[tuple[float, str, str, bool]] = []  # (t, aksi, state, ok)

    # ---------------- kontrak adapter

    def capabilities(self) -> frozenset[str]:
        return self._caps

    def observe(self) -> Observation:
        with self._lock:
            now = self.clock.now()
            self._advance(now)
            captured = now - self.frame_lag_s
            state = self._state_at(captured)
            self._seq += 1
            return Observation(state=state, captured_at=captured, seq=self._seq,
                               confidence=self.confidence.get(state, 1.0),
                               facts=self.facts)

    def act(self, action: Action) -> ActResult:
        with self._lock:
            now = self.clock.now()
            self._advance(now)
            name = action.name
            cur = self._history[-1][1]
            if name not in self.allowed:
                self.act_log.append((now, name, cur, False))
                return ActResult(False, now, f"ditolak: {name!r} di luar allowlist adapter")
            if name not in self._caps:
                self.act_log.append((now, name, cur, False))
                return ActResult(False, now, f"tidak didukung: {name!r}")
            self.actions_taken.append(name)
            self.act_log.append((now, name, cur, True))
            effect = self.transitions.get((cur, name)) or self.transitions.get(("*", name))
            if effect is not None:
                new_state, delay = effect
                if delay <= 0:
                    self._enter(new_state, now)
                else:
                    self._push(now + delay, new_state)
            return ActResult(True, now)

    # ---------------- kontrol simulasi (untuk test/demo)

    def inject(self, state: str, at: float | None = None) -> None:
        """Peristiwa luar: state berubah sendiri pada waktu `at` (default: sekarang)."""
        with self._lock:
            self._push(self.clock.now() if at is None else at, state)

    @property
    def current_state(self) -> str:
        with self._lock:
            self._advance(self.clock.now())
            return self._history[-1][1]

    # ---------------- internal

    def _push(self, due: float, state: str) -> None:
        self._n += 1
        heapq.heappush(self._pending, (due, self._n, state))

    def _enter(self, state: str, t: float) -> None:
        if state == self.PREVIOUS:
            state = self._history[-2][1] if len(self._history) >= 2 else self._history[-1][1]
        self._history.append((t, state))

    def _advance(self, now: float) -> None:
        while True:
            since, cur = self._history[-1]
            due_pending = self._pending[0][0] if self._pending else None
            due_auto = since + self.auto[cur][1] if cur in self.auto else None
            dues = [d for d in (due_pending, due_auto) if d is not None]
            if not dues or min(dues) > now:
                return
            if due_pending is not None and due_pending <= (due_auto if due_auto is not None
                                                           else due_pending):
                _, _, new = heapq.heappop(self._pending)
                self._enter(new, max(due_pending, since))
            else:
                self._enter(self.auto[cur][0], due_auto)

    def _state_at(self, t: float) -> str:
        state = self._history[0][1]
        for since, st in self._history:
            if since <= t:
                state = st
            else:
                break
        return state
