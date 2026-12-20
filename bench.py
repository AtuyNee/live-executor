"""Benchmark yang bisa diulang; menulis BENCHMARK.md.

    python3 bench.py [--quick] [--out BENCHMARK.md]

Mengukur (semua lokal, jam monotonik nyata):
 1. overhead kernel per langkah (SimulatedAdapter, transisi instan);
 2. latensi keputusan captured_at -> act (sim, HTTP fixture, CLI fixture);
 3. latensi transisi: aksi terkonfirmasi -> observasi state baru (HTTP, CLI);
 4. latensi eskalasi: observasi sensitif dikembalikan adapter -> event
    escalation_opened diterima klien long-poll /events lewat Unix socket;
 5. RTT GET /status daemon, biaya append log JSONL (dengan/tanpa fsync);
 6. perception: sidik ROI, classify, dHash, parse PPM.
Angka p50/p95/p99 metode nearest-rank. Ini BUKAN benchmark aplikasi atau
perangkat nyata: fixture lokal, loopback, mesin tempat dijalankan.
"""
from __future__ import annotations

import argparse
import math
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

import cli
import demo
import fixture_cli
from adapters import SimulatedAdapter
from cli_adapter import CliJsonAdapter
from daemon import Daemon, EventLog
from fixture_server import JOB_ACTIONS, FixtureProcess
from http_adapter import HttpJsonAdapter
from kernel import Executor, RealClock
from perception import Classifier, StateTemplate, Frame, dhash, encode_ppm, parse_pnm, roi_signature
from playbook import UNKNOWN, load_playbook, parse_playbook

HERE = Path(__file__).resolve().parent
PB_JOB = HERE / "playbooks" / "http-job.json"


def pct(xs: list[float], p: float) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def row(name: str, xs: list[float], unit: str = "ms", note: str = "") -> str:
    return (f"| {name} | {len(xs)} | {pct(xs, 50):.3f} | {pct(xs, 95):.3f} | "
            f"{pct(xs, 99):.3f} | {max(xs):.3f} | {note} |")


HEADER = "| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |\n|---|---|---|---|---|---|---|"


class Probe:
    """Pembungkus adapter: mencatat waktu observasi/aksi untuk metrik latensi."""

    def __init__(self, inner):
        self.inner = inner
        self.last_obs = None
        self.decision: list[float] = []     # captured_at observasi terakhir -> masuk act()
        self.transition: list[float] = []   # act() kembali ok -> observasi state baru kembali
        self.act_times: list[float] = []
        self._pending: tuple[float, str] | None = None

    def capabilities(self):
        return self.inner.capabilities()

    def observe(self):
        o = self.inner.observe()
        t = time.monotonic()
        if self._pending and o.state not in (self._pending[1], UNKNOWN):
            self.transition.append((t - self._pending[0]) * 1000)
            self._pending = None
        self.last_obs = o
        return o

    def act(self, action):
        t = time.monotonic()
        self.act_times.append(t)
        if self.last_obs is not None:
            self.decision.append((t - self.last_obs.captured_at) * 1000)
        r = self.inner.act(action)
        if r.ok:
            self._pending = (time.monotonic(), action.rule_state)
        return r

    def close(self):
        if hasattr(self.inner, "close"):
            self.inner.close()


# --------------------------------------------------------------------------

def chain_playbook(n: int):
    rules = [{"state": f"s{i}", "do": [f"go{i}"], "expect": [f"s{i + 1}" if i + 1 < n else "g"],
              "timeout_s": 1.0} for i in range(n)]
    return parse_playbook({"name": "rantai", "version": 1, "goal": ["g"],
                           "allowed_actions": [f"go{i}" for i in range(n)], "initial": ["s0"],
                           "limits": {"deadline_s": 60, "stale_after_s": 1.0, "poll_s": 0.001,
                                      "max_steps": n + 1, "max_visits": 2}, "rules": rules})


def bench_kernel(runs: int, steps: int) -> dict:
    pb = chain_playbook(steps)
    tr = {(f"s{i}", f"go{i}"): (f"s{i + 1}" if i + 1 < steps else "g", 0) for i in range(steps)}
    per_step, decision, raw = [], [], []
    for _ in range(runs):
        sim = SimulatedAdapter("s0", transitions=tr)
        p = Probe(sim)
        r = Executor(p, pb).run()
        assert r.ok, r.reason
        per_step += [(b - a) * 1000 for a, b in zip(p.act_times, p.act_times[1:])]
        decision += p.decision
    # Baseline: panggilan adapter langsung tanpa kernel (observe + act per langkah).
    from kernel import Action
    for _ in range(runs):
        sim = SimulatedAdapter("s0", transitions=tr)
        for i in range(steps):
            t = time.perf_counter()
            sim.observe()
            sim.act(Action(f"go{i}", f"s{i}"))
            raw.append((time.perf_counter() - t) * 1000)
    return {"per_step": per_step, "decision": decision, "raw": raw}


def bench_http(runs: int, n_obs: int) -> dict:
    pb = load_playbook(PB_JOB, JOB_ACTIONS)
    out = {"observe": [], "decision": [], "transition": [], "run": []}
    with FixtureProcess(faults={"loading_s": 0, "submitting_s": 0}) as fx:
        with HttpJsonAdapter(fx.url, JOB_ACTIONS) as a:
            a.observe()
            for _ in range(n_obs):
                t = time.perf_counter()
                a.observe()
                out["observe"].append((time.perf_counter() - t) * 1000)
        for _ in range(runs):
            fx.control(reset={"state": "home"})
            with HttpJsonAdapter(fx.url, JOB_ACTIONS) as b:
                p = Probe(b)
                r = Executor(p, pb).run()
            assert r.ok, r.reason
            out["decision"] += p.decision
            out["transition"] += p.transition
            out["run"].append(r.elapsed_s * 1000)
    return out


def bench_cli(runs: int, n_obs: int) -> dict:
    pb = load_playbook(PB_JOB, fixture_cli.ACTIONS)
    out = {"observe": [], "decision": [], "transition": [], "run": []}
    with tempfile.TemporaryDirectory() as d:
        sf = Path(d) / "s.json"
        fixture_cli.init_state(sf, faults={"loading_s": 0, "submitting_s": 0})
        st, acts = fixture_cli.fixture_commands(sf)
        with CliJsonAdapter(st, acts, timeout_s=0.9) as a:
            for _ in range(n_obs):
                t = time.perf_counter()
                a.observe()
                out["observe"].append((time.perf_counter() - t) * 1000)
        for _ in range(runs):
            fixture_cli.init_state(sf, faults={"loading_s": 0, "submitting_s": 0})
            with CliJsonAdapter(st, acts, timeout_s=0.9) as b:
                p = Probe(b)
                r = Executor(p, pb).run()
            assert r.ok, r.reason
            out["decision"] += p.decision
            out["transition"] += p.transition
            out["run"].append(r.elapsed_s * 1000)
    return out


def bench_daemon(n_esc: int, n_status: int) -> dict:
    marks: dict[str, float] = {}

    class SensitiveProbe(SimulatedAdapter):
        def __init__(self, key):
            super().__init__("login_required", transitions=demo.TRANSITIONS,
                             capabilities=demo.ACTIONS)
            self.key = key

        def observe(self):
            o = super().observe()
            marks.setdefault(self.key, time.monotonic())
            return o

    def factory(spec, d):
        key = spec["key"]
        return SensitiveProbe(key), f"sim:bench-{key}", {"type": "bench", "key": key}

    out = {"esc": [], "status": [], "append": [], "append_fsync": []}
    with tempfile.TemporaryDirectory() as tmp:
        sock = str(Path(tmp) / "run" / "d.sock")
        d = Daemon(socket_path=sock, state_dir=Path(tmp) / "st",
                   adapter_factories={"bench": factory}).start()
        try:
            for _ in range(20):
                cli.request(sock, "GET", "/status")
            for _ in range(n_status):
                t = time.perf_counter()
                cli.request(sock, "GET", "/status")
                out["status"].append((time.perf_counter() - t) * 1000)
            for i in range(n_esc):
                key = f"k{i}"
                head = cli.request(sock, "GET", "/status")["head_seq"]
                got: dict[str, float] = {}

                def poll():
                    since = head
                    while "t" not in got:
                        r = cli.get_events(sock, since, 5)
                        for e in r["events"]:
                            if e["type"] == "escalation_opened" and \
                                    e["escalation"]["target"] == f"sim:bench-{key}":
                                got["t"] = time.monotonic()
                        since = r["next"]
                th = threading.Thread(target=poll)
                th.start()
                time.sleep(0.002)   # long-poll sudah menunggu sebelum run dimulai
                cli.request(sock, "POST", "/runs", {"playbook": "demo.json",
                                                    "adapter": {"type": "bench", "key": key}})
                th.join(10)
                out["esc"].append((got["t"] - marks[key]) * 1000)
        finally:
            d.shutdown()
    # Log diukur di filesystem project (bukan /tmp yang bisa tmpfs, di mana fsync no-op).
    with tempfile.TemporaryDirectory(dir=HERE, prefix=".bench-") as tmp:
        out["fs"] = fs_type(Path(tmp))
        for fsync, key, n in ((False, "append", 2000), (True, "append_fsync", 200)):
            log = EventLog(Path(tmp) / f"bench-{key}.jsonl", fsync=fsync)
            for i in range(n):
                t = time.perf_counter()
                log.append("kernel", "run-000000000000", "0" * 64,
                           kernel={"t": 0.1, "ev": "aksi", "action": "open_job", "rule": "home"})
                out[key].append((time.perf_counter() - t) * 1000)
            log.close()
    return out


def bench_perception(quick: bool) -> dict:
    import test_perception as tp
    out = {}
    t1080 = bytearray(b"\x1e") * (1920 * 1080)
    for y in range(500, 580):
        t1080[y * 1920 + 800:y * 1920 + 1100] = bytes((x * 7) % 256 for x in range(300))
    f1080 = Frame(1920, 1080, bytes(t1080))
    n = 50 if quick else 200
    xs = []
    for _ in range(n):
        t = time.perf_counter()
        roi_signature(f1080, (800, 500, 300, 80))
        xs.append((time.perf_counter() - t) * 1000)
    out["roi_1080"] = xs
    templates = [StateTemplate.from_frame(name, fn(), tp.ROIS)
                 for name, fn in (("home", tp.home), ("popup", tp.popup), ("loading", tp.loading))]
    clf = Classifier(templates)
    frames = [tp.home(noise=4, seed=s) for s in range(10)]
    xs = []
    for i in range(n):
        t = time.perf_counter()
        c = clf.classify(frames[i % 10])
        xs.append((time.perf_counter() - t) * 1000)
        assert c.state == "home"
    out["classify_160"] = xs
    xs = []
    for _ in range(10 if quick else 30):
        t = time.perf_counter()
        dhash(f1080)
        xs.append((time.perf_counter() - t) * 1000)
    out["dhash_1080"] = xs
    ppm = encode_ppm(f1080)
    xs = []
    for _ in range(3 if quick else 8):
        t = time.perf_counter()
        parse_pnm(ppm)
        xs.append((time.perf_counter() - t) * 1000)
    out["ppm_1080"] = xs
    return out


def fs_type(path: Path) -> str:
    """Jenis filesystem untuk path (dari /proc/mounts, mount terpanjang yang cocok)."""
    best, typ = "", "?"
    rp = str(path.resolve())
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            parts = line.split()
            mnt = parts[1].replace("\\040", " ")
            if (rp == mnt or rp.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best):
                best, typ = mnt, parts[2]
    except OSError:
        pass
    return typ


def machine() -> list[str]:
    cpu = "?"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem = "?"
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                mem = f"{int(line.split()[1]) / 1024 / 1024:.1f} GiB"
    except OSError:
        pass
    la = os.getloadavg()
    return [f"- Tanggal: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
            f"- OS: {platform.system()} {platform.release()} ({platform.machine()})",
            f"- CPU: {cpu}; {os.cpu_count()} CPU logis",
            f"- RAM: {mem}; loadavg saat mulai: {la[0]:.2f} {la[1]:.2f} {la[2]:.2f}",
            f"- Python: {platform.python_version()} ({platform.python_implementation()}), "
            f"stdlib saja"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="sampel lebih sedikit")
    ap.add_argument("--out", default=str(HERE / "BENCHMARK.md"))
    a = ap.parse_args()
    q = a.quick
    t_all = time.monotonic()
    env = machine()
    print("kernel...", flush=True)
    k = bench_kernel(20 if q else 100, 50)
    print("http...", flush=True)
    h = bench_http(10 if q else 40, 200 if q else 1000)
    print("cli...", flush=True)
    c = bench_cli(5 if q else 20, 30 if q else 150)
    print("daemon...", flush=True)
    d = bench_daemon(50 if q else 300, 200 if q else 1000)
    print("perception...", flush=True)
    p = bench_perception(q)
    dur = time.monotonic() - t_all

    L = ["# BENCHMARK perantara live", "",
         f"Dihasilkan `python3 bench.py{' --quick' if q else ''}` ({dur:.0f} s). Ulangi dengan "
         "perintah yang sama; angka berlaku untuk mesin ini saja.", "",
         "## Kondisi mesin", "", *env, "",
         "Semua lingkungan adalah fixture lokal (SimulatedAdapter, fixture_server.py lewat "
         "loopback, fixture_cli.py lewat subprocess). BUKAN aplikasi, browser, atau perangkat "
         "nyata; tidak ada jaringan di luar loopback.", "",
         "## 1. Kernel", "", HEADER,
         row("overhead kernel per langkah (act->act berikutnya)", k["per_step"],
             note="rantai 50 rule aksi, transisi instan; mencakup 2 thread watchdog per langkah"),
         row("baseline adapter langsung (observe+act, tanpa kernel)", k["raw"],
             note="selisih dengan baris atas = biaya kernel"),
         row("keputusan captured_at -> act (sim)", k["decision"],
             note="umur observasi saat aksi dikirim"),
         "", "## 2. Adapter HTTP (fixture_server, loopback)", "", HEADER,
         row("observe() HTTP", h["observe"], note="1 koneksi TCP per request"),
         row("keputusan captured_at -> act (HTTP)", h["decision"]),
         row("transisi: aksi terkonfirmasi -> state baru teramati", h["transition"],
             note="timer fixture 0; fixture menerapkan aksi sebelum membalas, jadi biasanya = 1 observe()"),
         row("run http-job penuh (3 aksi, 5 transisi)", h["run"]),
         "", "## 3. Adapter CLI (fixture_cli, subprocess `python3 -I`)", "", HEADER,
         row("observe() CLI", c["observe"], note="didominasi spawn interpreter Python"),
         row("keputusan captured_at -> act (CLI)", c["decision"],
             note="captured_at = saat spawn status, jadi termasuk durasi proses status"),
         row("transisi: aksi terkonfirmasi -> state baru teramati", c["transition"]),
         row("run http-job penuh lewat CLI", c["run"]),
         "", "## 4. Daemon (Unix socket)", "", HEADER,
         row("eskalasi: observasi sensitif -> event diterima klien long-poll", d["esc"],
             note="POST /runs, state awal sensitif, klien menunggu di GET /events?wait=5"),
         row("RTT GET /status", d["status"], note="1 koneksi per request"),
         row("append event JSONL (write, tanpa fsync)", d["append"],
             note=f"filesystem {d['fs']}"),
         row("append event JSONL dengan --fsync", d["append_fsync"],
             note=f"filesystem {d['fs']}; tergantung media penyimpanan"),
         "", "## 5. Perception (Python murni)", "", HEADER,
         row("sidik ROI 300x80 dari frame 1920x1080", p["roi_1080"]),
         row("classify 3 template, frame 160x120, noise ±4", p["classify_160"]),
         row("dHash seluruh frame 1920x1080", p["dhash_1080"]),
         row("parse PPM P6 1920x1080 -> gray", p["ppm_1080"], note="jangan di jalur panas"),
         "", "## Cara membaca / batas", "",
         "- p50/p95/p99 = nearest-rank atas semua sampel; maks dicantumkan agar ekor terlihat.",
         "- \"Keputusan captured_at -> act\" = umur observasi dasar saat aksi dikirim (bukan "
         "waktu reaksi terhadap peristiwa dunia nyata; itu juga bergantung poll_s dan "
         "latensi sumber observasi).",
         "- Overhead kernel didominasi pembuatan thread watchdog per panggilan observe/act "
         "(isolasi panggilan macet). Ini pilihan sadar demi keamanan; pool thread bisa "
         "mengurangi biaya bila perlu.",
         "- CLI: setiap observasi = satu proses baru; untuk lingkungan yang butuh polling "
         "cepat, adapter HTTP/daemon-lingkungan lebih cocok.",
         "- Angka tidak memberi gambaran latensi perangkat Android/browser/game nyata.", ""]
    Path(a.out).write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
