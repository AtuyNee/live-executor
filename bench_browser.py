"""Benchmark BrowserAdapter (Chromium headless lokal + fixture_web loopback).

    python3 bench_browser.py [--observe N] [--runs N]

Mengukur di mesin lokal (BUKAN situs nyata):
- start Chromium + sambung CDP (per adapter baru);
- observe() steady state di halaman form (snapshot DOM + klasifikasi);
- aksi type -> observasi pertama yang menunjukkan state baru (act + observe);
- run penuh playbook browser-job.json (7 langkah, termasuk loading 0,3 s fixture).
"""
from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

from browser_adapter import BrowserAdapter
from fixture_web import FIXTURE_WEB_ACTIONS, FIXTURE_WEB_STATE_RULES, FixtureWebProcess
from kernel import Action, Executor
from playbook import load_playbook

HERE = Path(__file__).resolve().parent


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def row(name: str, xs_ms: list[float]) -> str:
    return (f"| {name} | {len(xs_ms)} | {pct(xs_ms, 50):.2f} | {pct(xs_ms, 95):.2f} | "
            f"{pct(xs_ms, 99):.2f} | {max(xs_ms):.2f} |")


def adapter(fx: FixtureWebProcess) -> BrowserAdapter:
    return BrowserAdapter(fx.variant_url(), state_rules=FIXTURE_WEB_STATE_RULES,
                          actions=FIXTURE_WEB_ACTIONS)


def wait(a: BrowserAdapter, state: str) -> None:
    for _ in range(500):
        if a.observe().state == state:
            return
        time.sleep(0.005)
    raise RuntimeError(f"state {state} tidak tercapai")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--observe", type=int, default=300)
    ap.add_argument("--runs", type=int, default=5)
    a = ap.parse_args()
    pb = load_playbook(HERE / "playbooks" / "browser-job.json")
    starts, obs, trans, runs = [], [], [], []
    with FixtureWebProcess() as fx:
        t = time.monotonic()
        ad = adapter(fx)
        starts.append((time.monotonic() - t) * 1000)
        try:
            wait(ad, "blank")
            ad.act(Action("open_home", "blank"))
            wait(ad, "home")
            ad.act(Action("start_job", "home"))
            wait(ad, "form_empty")
            for _ in range(a.observe):
                t = time.perf_counter()
                o = ad.observe()
                obs.append((time.perf_counter() - t) * 1000)
                assert o.state == "form_empty", o.state
            for _ in range(30):
                t = time.perf_counter()
                assert ad.act(Action("type_name", "form_empty")).ok
                while ad.observe().state != "form_filled":
                    pass
                trans.append((time.perf_counter() - t) * 1000)
                ad.close()
                t = time.monotonic()
                ad = adapter(fx)
                starts.append((time.monotonic() - t) * 1000)
                wait(ad, "blank")
                ad.act(Action("open_home", "blank"))
                wait(ad, "home")
                ad.act(Action("start_job", "home"))
                wait(ad, "form_empty")
                if len(trans) >= 10:
                    break
        finally:
            ad.close()
        for _ in range(a.runs):
            ad = adapter(fx)
            try:
                t = time.monotonic()
                res = Executor(ad, pb).run()
                runs.append((time.monotonic() - t) * 1000)
                assert res.status == "goal", res.reason
            finally:
                ad.close()
    print("| Metrik (ms) | n | p50 | p95 | p99 | maks |")
    print("|---|---|---|---|---|---|")
    print(row("start Chromium + CDP", starts))
    print(row("observe() steady state (form)", obs))
    print(row("act type -> state baru teramati", trans))
    print(row("run penuh browser-job (goal)", runs))
    print(f"\nmedian observe {statistics.median(obs):.2f} ms; fixture loopback, Chromium headless lokal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
