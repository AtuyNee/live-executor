"""Pipa frame Android nyata + atlas state untuk perantara live (tahap 6).

Sumber frame: `adb exec-out screenrecord --output-format=h264 -` (layar
utama, tanpa virtual screen) -> ffmpeg decode/scale -> rgb24 pipe ->
thread pembaca -> LatestFrameBuffer (gray) + frame warna terakhir untuk
snapshot bukti. screenrecord punya batas durasi (~3 menit) dan encoder
VFR: layar statis menghasilkan sedikit frame. Karena itu kesehatan
stream dilaporkan terpisah dari umur frame:

- frame_age_s: umur frame terakhir yang benar-benar diterima.
- stream_alive: proses adb+ffmpeg masih hidup.
- heartbeat: fps filter ffmpeg menduplikasi frame terakhir pada 30 fps
  selama input hidup; duplikat ditandai `duplicated=True` dan TIDAK
  memperbarui captured_at konten. Klasifikasi boleh memakai frame lama
  hanya bila stream_alive dan tidak ada frame konten baru (layar tidak
  berubah), bukan karena timestamp dipalsukan.

Atlas state (JSON): tiap state punya ROI template (sidik mean/std/dHash
dari perception), elemen bernama (koordinat relatif + aksi aman),
transisi terverifikasi, dan aksi terlarang. Classifier perception
mengembalikan state+confidence+margin; monitor hanya mengeluarkan event
saat state berubah atau unknown, bukan banjir frame mentah.

Kontrol sesi pemetaan lewat JSON-lines stdin/stdout agar supervisor
(Muse) bisa mengemudi langkah demi langkah:
  {"cmd":"stats"} {"cmd":"snap","name":"main"} {"cmd":"tap","x":0.5,"y":0.5}
  {"cmd":"back"} {"cmd":"classify"} {"cmd":"learn","state":"ak_main",
   "rois":{"topbar":[0,0,800,40]}} {"cmd":"wait_change","timeout":10}
  {"cmd":"quit"}
Setiap respons satu baris JSON. Event state-change dicetak sebagai
{"event":"state",...} di antara respons.

Batas: modul ini tidak tahu game apa pun. Koordinat tap relatif 0..1
terhadap layar fisik; pemetaan atlas menentukan apa yang aman disentuh.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from android_adapter import LatestFrameBuffer
from perception import (CellGrid, Classifier, Debouncer, Frame, RoiCheck,
                        RoiSignature, StateTemplate, diff_mean_abs,
                        roi_signature)
from bridge_policy import DumpContext, DumpGate
from playbook import UNKNOWN
from uiautomator_probe import run_uiautomator_dump

WORK_W, WORK_H = 800, 360  # resolusi kerja landscape (dari 1600x720)


# --------------------------------------------------------------------------
# Atlas

@dataclass
class Atlas:
    path: Path
    states: dict = field(default_factory=dict)  # state_id -> dict

    @classmethod
    def load(cls, path: str | Path) -> "Atlas":
        p = Path(path)
        if p.exists():
            data = json.loads(p.read_text())
            return cls(p, data.get("states", {}))
        return cls(p, {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(
            {"version": 1, "work_size": [WORK_W, WORK_H],
             "states": self.states}, ensure_ascii=False, indent=1))

    def learn(self, state: str, frame: Frame, rois: dict, *,
              description: str = "", elements: dict | None = None,
              forbidden: list | None = None, frame_file: str = "") -> None:
        checks = {}
        for name, roi in rois.items():
            sig = roi_signature(frame, tuple(roi))
            checks[name] = {"roi": list(roi), "mean": sig.mean,
                            "std": sig.std, "dhash": sig.dhash}
        prev = self.states.get(state, {})
        self.states[state] = {
            "description": description or prev.get("description", ""),
            "frame_file": frame_file or prev.get("frame_file", ""),
            "checks": checks,
            "elements": elements if elements is not None else prev.get("elements", {}),
            "transitions": prev.get("transitions", []),
            "forbidden": forbidden if forbidden is not None else prev.get("forbidden", []),
            "learned_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        self.save()

    def add_transition(self, src: str, action: str, dst: str,
                       evidence: str = "") -> None:
        st = self.states.setdefault(src, {"checks": {}, "elements": {},
                                          "transitions": [], "forbidden": []})
        tr = {"action": action, "to": dst, "evidence": evidence}
        if tr not in st["transitions"]:
            st["transitions"].append(tr)
        self.save()

    def classifier(self, **kw) -> Classifier | None:
        templates = []
        for state, data in self.states.items():
            if not data.get("checks"):
                continue
            checks = tuple(
                RoiCheck(name, tuple(c["roi"]),
                         RoiSignature(c["mean"], c["std"], c["dhash"]))
                for name, c in data["checks"].items())
            templates.append(StateTemplate(state, checks))
        return Classifier(templates, **kw) if templates else None


# --------------------------------------------------------------------------
# Monitor state: event hanya saat berubah / unknown

class StateMonitor:
    def __init__(self, classifier: Classifier | None, debounce_k: int = 2):
        self.classifier = classifier
        self.debouncer = Debouncer(debounce_k)
        self.current: str = UNKNOWN
        self.confidence = 0.0
        self.since = time.monotonic()
        self.last_scores: dict = {}
        self._last_seq = -1

    def set_classifier(self, classifier: Classifier | None) -> None:
        self.classifier = classifier
        self.debouncer.reset()
        self.current, self.confidence = UNKNOWN, 0.0
        self._last_seq = -1

    def feed(self, frame: Frame, seq: int) -> dict | None:
        """Klasifikasi satu frame baru; event dict bila state berubah."""
        if self.classifier is None or seq == self._last_seq:
            return None
        self._last_seq = seq
        cls = self.classifier.classify(frame)
        self.last_scores = {k: (round(v, 3) if math.isfinite(v) else None)
                            for k, v in cls.scores.items()}
        deb = self.debouncer.feed(cls.state, cls.confidence)
        if deb.state == UNKNOWN and cls.state != UNKNOWN:
            return None  # transisi menuju state dikenal; tunggu debounce
        if deb.state == UNKNOWN:
            self._unknown_streak = getattr(self, "_unknown_streak", 0) + 1
            if self._unknown_streak < 3 and self.current != UNKNOWN:
                return None  # unknown sesaat (animasi) belum dieskalasi
        else:
            self._unknown_streak = 0
        if deb.state != self.current:
            prev, self.current = self.current, deb.state
            self.confidence = deb.confidence
            self.since = time.monotonic()
            return {"event": "state", "from": prev, "to": deb.state,
                    "confidence": deb.confidence, "reason": cls.reason,
                    "scores": self.last_scores, "seq": seq}
        self.confidence = max(self.confidence, deb.confidence) \
            if deb.state != UNKNOWN else 0.0
        return None


# --------------------------------------------------------------------------
# Sumber frame nyata

class LiveFrameSource:
    """adb screenrecord h264 -> ffmpeg -> rgb24 WORK_W x WORK_H."""

    def __init__(self, adb_path: str, serial: str, *,
                 bit_rate: int = 4_000_000, fps: int = 30):
        self.adb_path, self.serial = adb_path, serial
        self.bit_rate, self.fps = bit_rate, fps
        self.buffer = LatestFrameBuffer()
        self._rgb: bytes | None = None
        self._lock = threading.Lock()
        self.frames = 0
        self.content_frames = 0
        self.restarts = 0
        self.started_at: float | None = None
        self.last_content_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._procs: list[subprocess.Popen] = []
        self.on_event = lambda ev: None  # callback event dict

    # -- proses ---------------------------------------------------------
    def _spawn(self) -> subprocess.Popen:
        adb = subprocess.Popen(
            [self.adb_path, "-s", self.serial, "exec-out", "screenrecord",
             "--output-format=h264", "--bit-rate", str(self.bit_rate), "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ff = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-fflags", "nobuffer", "-flags",
             "low_delay", "-i", "pipe:0", "-vf",
             f"fps={self.fps},scale={WORK_W}:{WORK_H}",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
            stdin=adb.stdout, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL)
        if adb.stdout:
            adb.stdout.close()
        self._procs = [adb, ff]
        return ff

    def start(self) -> None:
        self.started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for p in self._procs:
            try:
                p.kill()
            except OSError:
                pass

    @property
    def stream_alive(self) -> bool:
        return bool(self._procs) and all(p.poll() is None for p in self._procs)

    def _run(self) -> None:
        frame_bytes = WORK_W * WORK_H * 3
        # Sinyal konten = diff sel kasar, BUKAN persamaan byte persis:
        # H.264 lossy membuat layar diam pun berubah beberapa byte/frame,
        # sehingga gray != prev_gray hampir selalu true (kritik Claude
        # putaran 2). Ambang awal 8 level gray; dikalibrasi dari noise
        # statis terukur pada fase A tes HP berikutnya.
        grid = CellGrid()
        prev_sig: tuple[float, ...] | None = None
        while not self._stop.is_set():
            ff = self._spawn()
            assert ff.stdout is not None
            while not self._stop.is_set():
                data = ff.stdout.read(frame_bytes)
                if not data or len(data) < frame_bytes:
                    break
                now = time.monotonic()
                arr = np.frombuffer(data, dtype=np.uint8).reshape(
                    WORK_H, WORK_W, 3).astype(np.uint16)
                gray = ((arr[:, :, 0] * 299 + arr[:, :, 1] * 587
                         + arr[:, :, 2] * 114 + 500) // 1000).astype(
                             np.uint8).tobytes()
                self.frames += 1
                frame = Frame(WORK_W, WORK_H, gray)
                sig = grid.signature(frame)
                changed = prev_sig is None or bool(grid.diff(prev_sig, sig).changed)
                with self._lock:
                    self._rgb = data
                if changed:
                    # frame konten baru: captured_at jujur = sekarang
                    self.content_frames += 1
                    self.last_content_at = now
                    prev_sig = sig
                    try:
                        self.buffer.put(Frame(WORK_W, WORK_H, gray), now)
                    except Exception:
                        self.buffer.reset()
                        self.buffer.put(Frame(WORK_W, WORK_H, gray), now)
            if self._stop.is_set():
                break
            self.restarts += 1
            for p in self._procs:
                try:
                    p.kill()
                except OSError:
                    pass
            # Circuit breaker: restart tanpa batas membanjiri jalur
            # jaringan/ADB (insiden 20 Des 2026: 284 restart/264 dtk,
            # koneksi perangkat relogin berulang). Backoff eksponensial dan
            # berhenti total setelah 5 restart; supervisor yang memutuskan.
            if self.restarts > 5:
                self.on_event({"event": "stream_dead",
                               "restarts": self.restarts,
                               "reason": "circuit breaker: >5 restart"})
                break
            backoff = min(30.0, 2.0 ** self.restarts)
            self.on_event({"event": "stream_restart",
                           "restarts": self.restarts, "backoff_s": backoff})
            time.sleep(backoff)

    # -- akses ----------------------------------------------------------
    def latest_rgb(self) -> bytes | None:
        with self._lock:
            return self._rgb

    def stats(self) -> dict:
        now = time.monotonic()
        sample = self.buffer.latest()
        elapsed = now - self.started_at if self.started_at else 0
        return {
            "stream_alive": self.stream_alive,
            "frames_decoded": self.frames,
            "content_frames": self.content_frames,
            "restarts": self.restarts,
            "decoded_fps_avg": round(self.frames / elapsed, 2) if elapsed else 0,
            "frame_age_s": round(now - sample.captured_at, 3) if sample else None,
            "frame_seq": sample.seq if sample else None,
            "dropped_unread": self.buffer.dropped,
        }


# --------------------------------------------------------------------------
# Sesi pemetaan JSON-lines

class MappingSession:
    def __init__(self, adb_path: str, serial: str, atlas: Atlas,
                 frames_dir: Path, screen: tuple[int, int] = (1600, 720)):
        self.adb_path, self.serial = adb_path, serial
        self.atlas, self.frames_dir = atlas, frames_dir
        self.screen = screen
        self.source = LiveFrameSource(adb_path, serial)
        self.monitor = StateMonitor(atlas.classifier())
        self._out_lock = threading.Lock()
        self.source.on_event = self.emit
        self.dump_gate = DumpGate()
        self._monitor_thread = threading.Thread(target=self._monitor_loop,
                                                daemon=True)

    def emit(self, obj: dict) -> None:
        with self._out_lock:
            print(json.dumps(obj, ensure_ascii=False), flush=True)

    def _monitor_loop(self) -> None:
        while True:
            sample = self.source.buffer.latest()
            if sample is not None:
                ev = self.monitor.feed(sample.frame, sample.seq)
                if ev:
                    ev["frame_age_s"] = round(
                        time.monotonic() - sample.captured_at, 3)
                    self.emit(ev)
            time.sleep(0.03)

    # -- aksi -----------------------------------------------------------
    def _adb_input(self, *args: str) -> tuple[int, float]:
        t0 = time.monotonic()
        p = subprocess.run([self.adb_path, "-s", self.serial, "shell",
                            "input", *args], capture_output=True, timeout=10)
        return p.returncode, time.monotonic() - t0

    def tap(self, x: float, y: float) -> dict:
        px = round(x * (self.screen[0] - 1))
        py = round(y * (self.screen[1] - 1))
        before = self.source.buffer.latest()
        t0 = time.monotonic()
        rc, dur = self._adb_input("tap", str(px), str(py))
        return {"ok": rc == 0, "tap_px": [px, py], "adb_roundtrip_s":
                round(dur, 3), "sent_at_mono": t0,
                "state_before": self.monitor.current,
                "seq_before": before.seq if before else None}

    def wait_change(self, timeout: float = 10.0,
                    to_state: str | None = None) -> dict:
        """Tunggu state berubah (atau mencapai to_state); ukur delay."""
        t0 = time.monotonic()
        start_state = self.monitor.current
        start_sample = self.source.buffer.latest()
        start_seq = start_sample.seq if start_sample else 0
        first_new_frame_at = None
        while time.monotonic() - t0 < timeout:
            sample = self.source.buffer.latest()
            if sample and sample.seq > start_seq and first_new_frame_at is None:
                first_new_frame_at = time.monotonic()
            cur = self.monitor.current
            if to_state and cur == to_state:
                break
            if not to_state and cur != start_state and cur != UNKNOWN:
                break
            time.sleep(0.02)
        return {"state": self.monitor.current,
                "confidence": self.monitor.confidence,
                "waited_s": round(time.monotonic() - t0, 3),
                "first_new_frame_after_s": (
                    round(first_new_frame_at - t0, 3)
                    if first_new_frame_at else None),
                "scores": self.monitor.last_scores}

    def snap(self, name: str) -> dict:
        rgb = self.source.latest_rgb()
        if rgb is None:
            return {"ok": False, "error": "belum ada frame"}
        from PIL import Image
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        path = self.frames_dir / f"{name}.png"
        Image.frombytes("RGB", (WORK_W, WORK_H), rgb).save(path)
        sample = self.source.buffer.latest()
        return {"ok": True, "file": str(path),
                "state": self.monitor.current,
                "confidence": self.monitor.confidence,
                "frame_age_s": round(time.monotonic() - sample.captured_at, 3)
                if sample else None, "scores": self.monitor.last_scores}

    def probe_uiautomator(self, req: dict) -> dict:
        """Probe awal aplikasi native lewat DumpGate.

        Dump bukan verifikasi per hop dan ditolak saat recording, sesi
        accessibility, atau aksi penting berjalan. Konteks wajib
        dinyatakan pemanggil secara eksplisit; key yang hilang adalah
        invalid_context, bukan izin diam-diam. Generasi foreground juga
        dinyatakan pemanggil, jadi aturan satu probe berlaku untuk
        generasi yang dinyatakan itu.
        """
        required = {"foreground_generation", "recording_active",
                    "accessibility_session_active",
                    "important_action_active"}
        if not required.issubset(req):
            return {"ok": False, "refused": True,
                    "reason": "invalid_context",
                    "missing": sorted(required - set(req))}
        context = DumpContext(
            purpose=str(req.get("purpose", "initial_native_probe")),
            foreground_generation=int(req.get("foreground_generation", 0)),
            per_hop_verification=bool(req.get("per_hop_verification", False)),
            recording_active=bool(req.get("recording_active", False)),
            accessibility_session_active=bool(
                req.get("accessibility_session_active", False)),
            important_action_active=bool(
                req.get("important_action_active", False)),
        )

        def runner(argv: tuple[str, ...]) -> str:
            proc = subprocess.run(
                [self.adb_path, "-s", self.serial, *argv],
                capture_output=True, text=True, timeout=15)
            if proc.returncode != 0:
                raise RuntimeError(f"dump gagal exit {proc.returncode}")
            return proc.stdout

        return run_uiautomator_dump(
            runner, self.dump_gate, context, now=time.monotonic(),
            screen_w=self.screen[0], screen_h=self.screen[1])

    def handle(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "stats":
            return {"ok": True, **self.source.stats(),
                    "state": self.monitor.current,
                    "confidence": self.monitor.confidence,
                    "scores": self.monitor.last_scores,
                    "atlas_states": sorted(self.atlas.states)}
        if cmd == "probe_uiautomator":
            return self.probe_uiautomator(req)
        if cmd == "snap":
            return self.snap(req["name"])
        if cmd == "tap":
            return self.tap(float(req["x"]), float(req["y"]))
        if cmd == "back":
            rc, dur = self._adb_input("keyevent", "KEYCODE_BACK")
            return {"ok": rc == 0, "adb_roundtrip_s": round(dur, 3),
                    "state_before": self.monitor.current}
        if cmd == "home":
            rc, dur = self._adb_input("keyevent", "KEYCODE_HOME")
            return {"ok": rc == 0, "adb_roundtrip_s": round(dur, 3)}
        if cmd == "swipe":
            w, h = self.screen
            rc, dur = self._adb_input(
                "swipe", str(round(req["x"] * (w - 1))),
                str(round(req["y"] * (h - 1))),
                str(round(req["x2"] * (w - 1))),
                str(round(req["y2"] * (h - 1))),
                str(int(req.get("ms", 300))))
            return {"ok": rc == 0, "adb_roundtrip_s": round(dur, 3)}
        if cmd == "wait_change":
            return {"ok": True, **self.wait_change(
                float(req.get("timeout", 10)), req.get("to_state"))}
        if cmd == "learn":
            sample = self.source.buffer.latest()
            if sample is None:
                return {"ok": False, "error": "belum ada frame"}
            self.atlas.learn(req["state"], sample.frame, req["rois"],
                             description=req.get("description", ""),
                             elements=req.get("elements"),
                             forbidden=req.get("forbidden"),
                             frame_file=req.get("frame_file", ""))
            self.monitor.set_classifier(self.atlas.classifier())
            return {"ok": True, "learned": req["state"],
                    "atlas_states": sorted(self.atlas.states)}
        if cmd == "transition":
            self.atlas.add_transition(req["from"], req["action"], req["to"],
                                      req.get("evidence", ""))
            return {"ok": True}
        if cmd == "classify":
            sample = self.source.buffer.latest()
            if sample is None or self.monitor.classifier is None:
                return {"ok": False, "error": "frame/classifier belum ada"}
            cls = self.monitor.classifier.classify(sample.frame)
            return {"ok": True, "state": cls.state,
                    "confidence": cls.confidence, "reason": cls.reason,
                    "scores": {k: round(v, 3) for k, v in cls.scores.items()}}
        if cmd == "sleep":
            time.sleep(float(req.get("s", 1)))
            return {"ok": True, "state": self.monitor.current}
        if cmd == "quit":
            return {"ok": True, "bye": True}
        return {"ok": False, "error": f"cmd tidak dikenal: {cmd}"}

    def run(self) -> None:
        self.source.start()
        self._monitor_thread.start()
        self.emit({"event": "ready", "atlas_states":
                   sorted(self.atlas.states)})
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                resp = self.handle(json.loads(line))
            except Exception as e:  # noqa: BLE001 - laporkan, jangan mati
                resp = {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
            self.emit(resp)
            if resp.get("bye"):
                break
        self.source.stop()


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--adb", required=True)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--atlas", required=True)
    ap.add_argument("--frames-dir", required=True)
    ap.add_argument("--screen", default="1600x720")
    a = ap.parse_args(argv)
    w, h = (int(v) for v in a.screen.split("x"))
    session = MappingSession(a.adb, a.serial, Atlas.load(a.atlas),
                             Path(a.frames_dir), (w, h))
    session.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
