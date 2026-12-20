"""Benchmark HttpJsonAdapter vs fixture_server (subprocess, loopback).

    python3 bench_http.py [--observe N] [--runs M]

Mengukur (1) latensi observe() end-to-end dan (2) durasi run playbook
http-job dengan timer fixture = 0 (loading_s/submitting_s = 0) sehingga
yang terukur hanya overhead kernel + HTTP + kuantisasi polling. Angka
berlaku untuk mesin tempat dijalankan; ini BUKAN benchmark perangkat nyata.
"""
from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

from fixture_server import JOB_ACTIONS, FixtureProcess
from http_adapter import HttpJsonAdapter
from kernel import Executor
from playbook import load_playbook

PB = Path(__file__).resolve().parent / "playbooks" / "http-job.json"


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--observe", type=int, default=500)
    ap.add_argument("--runs", type=int, default=30)
    args = ap.parse_args()
    pb = load_playbook(PB, JOB_ACTIONS)
    with FixtureProcess(faults={"loading_s": 0, "submitting_s": 0}) as fx:
        with HttpJsonAdapter(fx.url, JOB_ACTIONS) as a:
            a.observe()  # pemanasan
            lat = []
            for _ in range(args.observe):
                t = time.perf_counter()
                a.observe()
                lat.append((time.perf_counter() - t) * 1000)
            print(f"observe() n={len(lat)}: p50 {statistics.median(lat):.2f} ms, "
                  f"p95 {pct(lat, 95):.2f} ms, maks {max(lat):.2f} ms")
            runs, steps = [], 0
            for _ in range(args.runs):
                fx.control(reset={"state": "home"})
                # server_seq kembali 0 -> pakai adapter baru per run (kontinuitas putus).
                with HttpJsonAdapter(fx.url, JOB_ACTIONS) as b:
                    r = Executor(b, pb).run()
                if not r.ok:
                    raise SystemExit(f"run gagal: {r.code} {r.reason}")
                runs.append(r.elapsed_s * 1000)
                steps = len(r.transitions)
            print(f"run http-job n={len(runs)} ({steps} transisi, 3 aksi): "
                  f"p50 {statistics.median(runs):.1f} ms, p95 {pct(runs, 95):.1f} ms, "
                  f"maks {max(runs):.1f} ms")


if __name__ == "__main__":
    main()
