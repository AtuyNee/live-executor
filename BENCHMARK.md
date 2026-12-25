# BENCHMARK perantara live

Dihasilkan `python3 bench.py` (29 s). Ulangi dengan perintah yang sama; angka berlaku untuk mesin ini saja.

## Kondisi mesin

- Tanggal: 2026-12-19 13:31:54 UTC
- OS: Linux 7.0.0-58-generic (x86_64)
- CPU: AMD EPYC 9D25 126-Core Processor; 4 CPU logis
- RAM: 7.8 GiB; loadavg saat mulai: 0.25 0.47 0.34
- Python: 3.12.3 (CPython), stdlib saja

Semua lingkungan adalah fixture lokal (SimulatedAdapter, fixture_server.py lewat loopback, fixture_cli.py lewat subprocess). BUKAN aplikasi, browser, atau perangkat nyata; tidak ada jaringan di luar loopback.

## 1. Kernel

| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |
|---|---|---|---|---|---|---|
| overhead kernel per langkah (act->act berikutnya) | 4900 | 0.174 | 0.295 | 0.516 | 32.269 | rantai 50 rule aksi, transisi instan; mencakup 2 thread watchdog per langkah |
| baseline adapter langsung (observe+act, tanpa kernel) | 5000 | 0.007 | 0.008 | 0.018 | 0.167 | selisih dengan baris atas = biaya kernel |
| keputusan captured_at -> act (sim) | 5000 | 0.093 | 0.167 | 0.278 | 13.453 | umur observasi saat aksi dikirim |

## 2. Adapter HTTP (fixture_server, loopback)

| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |
|---|---|---|---|---|---|---|
| observe() HTTP | 1000 | 0.547 | 0.777 | 0.931 | 2.144 | 1 koneksi TCP per request |
| keputusan captured_at -> act (HTTP) | 120 | 0.282 | 0.354 | 0.418 | 0.500 |  |
| transisi: aksi terkonfirmasi -> state baru teramati | 120 | 0.891 | 1.028 | 1.123 | 1.436 | timer fixture 0; fixture menerapkan aksi sebelum membalas, jadi biasanya = 1 observe() |
| run http-job penuh (3 aksi, 5 transisi) | 40 | 6.477 | 7.067 | 7.135 | 7.135 |  |

## 3. Adapter CLI (fixture_cli, subprocess `python3 -I`)

| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |
|---|---|---|---|---|---|---|
| observe() CLI | 150 | 51.217 | 54.856 | 59.716 | 62.806 | didominasi spawn interpreter Python |
| keputusan captured_at -> act (CLI) | 60 | 52.307 | 54.210 | 56.318 | 56.318 | captured_at = saat spawn status, jadi termasuk durasi proses status |
| transisi: aksi terkonfirmasi -> state baru teramati | 60 | 52.132 | 53.753 | 56.175 | 56.175 |  |
| run http-job penuh lewat CLI | 20 | 363.626 | 377.699 | 381.731 | 381.731 |  |

## 4. Daemon (Unix socket)

| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |
|---|---|---|---|---|---|---|
| eskalasi: observasi sensitif -> event diterima klien long-poll | 300 | 1.784 | 2.394 | 3.007 | 3.735 | POST /runs, state awal sensitif, klien menunggu di GET /events?wait=5 |
| RTT GET /status | 1000 | 0.527 | 0.758 | 1.179 | 4.090 | 1 koneksi per request |
| append event JSONL (write, tanpa fsync) | 2000 | 0.014 | 0.019 | 0.031 | 0.945 | filesystem overlay |
| append event JSONL dengan --fsync | 200 | 19.970 | 24.280 | 26.224 | 63.562 | filesystem overlay; tergantung media penyimpanan |

## 5. Perception (Python murni)

| Metrik | n | p50 ms | p95 ms | p99 ms | maks ms | Catatan |
|---|---|---|---|---|---|---|
| sidik ROI 300x80 dari frame 1920x1080 | 200 | 1.265 | 1.362 | 1.550 | 1.710 |  |
| classify 3 template, frame 160x120, noise ±4 | 200 | 2.532 | 2.876 | 3.015 | 3.774 |  |
| dHash seluruh frame 1920x1080 | 30 | 14.484 | 23.099 | 26.109 | 26.109 |  |
| parse PPM P6 1920x1080 -> gray | 8 | 365.462 | 388.910 | 388.910 | 388.910 | jangan di jalur panas |

## Cara membaca / batas

- p50/p95/p99 = nearest-rank atas semua sampel; maks dicantumkan agar ekor terlihat.
- "Keputusan captured_at -> act" = umur observasi dasar saat aksi dikirim (bukan waktu reaksi terhadap peristiwa dunia nyata; itu juga bergantung poll_s dan latensi sumber observasi).
- Overhead kernel didominasi pembuatan thread watchdog per panggilan observe/act (isolasi panggilan macet). Ini pilihan sadar demi keamanan; pool thread bisa mengurangi biaya bila perlu.
- CLI: setiap observasi = satu proses baru; untuk lingkungan yang butuh polling cepat, adapter HTTP/daemon-lingkungan lebih cocok.
- Angka tidak memberi gambaran latensi perangkat Android/browser/game nyata.


## 6. Perangkat nyata: Muse Bridge + Android Settings (26 Des 2026)

Satu perangkat dan satu jalur saja: Redmi 13C, Android 13/MIUI, Muse Bridge
0.2.5, target Android Settings (allowlist), VM Muse → CONNECT proxy
Tailscale → forwarder lokal → Wireless debugging; daemon Bridge lewat
`adb reverse`. Bukan USB/Wi-Fi lokal, bukan game/cloud stream. `p95` kasar
dengan n kecil praktis mendekati maksimum, jadi baca sebagai ekor kasar,
bukan persentil stabil.

| Jalur | n | median | p95 kasar/maks | Ukuran |
|---|---:|---:|---:|---:|
| `adb shell echo ok` | 10 | 640 ms | 744 ms | 3 B |
| persistent ADB shell `echo` | 15 | 676 ms | 757 ms | kecil |
| daemon ping→pong | 10 | 714 ms | 831 ms | 63 B |
| daemon layout/state Settings | 10 | 708 ms | 862 ms | 3.595 B |
| daemon screenshot JPEG 540×1200 | 5 | 1.297 ms | maks 2.479 ms | ±69 KB |
| screenshot penuh PNG `exec-out screencap` | 3 | 29.700 ms | maks 32.642 ms | ±1,524 MB |
| screenshot penuh PNG `screencap` + `adb pull` | 3 | 10.068 ms | maks 13.740 ms | ±1,524 MB |
| rencana lokal tap teks + wait + Back, request→hasil | 3 | 753 ms | maks 983 ms | 3 aksi |

Pengamatan, bukan benchmark stabil:

- Afirmasi lokal: 1 sukses terukur; kirim opsi→`running` 2.729 ms termasuk
  ketuk terprogram pada tab/rel dan RTT, lalu `running`→`executed` 471 ms
  di HP. Percobaan lain timeout karena rel auto-collapse sebelum ketuk
  terprogram tiba; timeout tidak menjalankan rencana.
- Recording Settings: 23 event (7 window, 10 snapshot, 4 scroll, 2 click),
  0 keyframe. Ini membuktikan batch event lokal, bukan throughput maksimum.
- Shadow: verdict "Would run", 5 langkah ACT dengan skor 0,89; panel
  terlihat kurang dari sekitar 3 detik setelah CHECK (tanpa timer presisi).
- Run storyboard yang sama 2× berhenti `escalated` tanpa tap buta saat
  keyframe berikutnya tidak dikenali dalam wait 5 detik. Pada run kedua,
  konfirmasi→progress pertama 3.228 ms dan hasil akhir 8.529 ms.
- Idle 60 detik tanpa `uiautomator dump`: generation accessibility tetap 1.

Kesimpulan: bottleneck dominan adalah RTT jalur jarak jauh sekitar
0,64–0,71 detik; payload layout 3,6 KB tidak mengubahnya berarti.
Persistent shell tidak terbukti lebih cepat pada jalur ini. Yang mengurangi
latensi ujung-ke-ujung adalah mengirim rencana/batch untuk dieksekusi lokal
dan memakai layout/event/JPEG kecil, bukan screenshot PNG penuh per langkah.
Kelemahan operasional yang terlihat: `adb reverse` hilang saat transport
ADB reconnect dan reconnect daemon dapat menunggu backoff puluhan detik
(teramati sekitar 52–73 detik). Angka ini tidak menjamin kecepatan pada
perangkat, jaringan, aplikasi, atau game lain.
