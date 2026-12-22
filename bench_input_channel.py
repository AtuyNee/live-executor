"""Benchmark overhead lokal kanal input: persisten vs spawn per aksi.

Memakai /bin/sh lokal sebagai pengganti `adb shell` (tanpa HP):
yang diukur murni overhead proses/pipa di VM, BUKAN latensi ADB/
Tailscale/HP. Angka HP hanya bisa dibuktikan saat perangkat siap.
"""
import statistics
import subprocess
import time

from input_channel import PersistentAdbShell

N = 200


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def main():
    # Persisten: satu /bin/sh, perintah echo penanda per aksi.
    # run_input mengirim `input tap ...`; di sh lokal `input` tidak
    # ada -> rc 127, tetapi penanda tetap kembali: overhead pipa sama.
    sh = PersistentAdbShell("/bin/sh", "local", timeout_s=5.0,
                            popen_factory=lambda a: subprocess.Popen(
                                ["/bin/sh"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL))
    lat = []
    for _ in range(N):
        t0 = time.monotonic()
        sh.run_input(("tap", "360", "800"))
        lat.append((time.monotonic() - t0) * 1000)
    sh.close()
    print(f"persisten  n={N} p50={statistics.median(lat):.3f} ms "
          f"p95={pct(lat, 0.95):.3f} ms spawn={sh.stats['spawn']}")

    lat = []
    for _ in range(N):
        t0 = time.monotonic()
        subprocess.run(["/bin/sh", "-c", "input tap 360 800"],
                       capture_output=True)
        lat.append((time.monotonic() - t0) * 1000)
    print(f"spawn/aksi n={N} p50={statistics.median(lat):.3f} ms "
          f"p95={pct(lat, 0.95):.3f} ms")


if __name__ == "__main__":
    main()
