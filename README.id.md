**Bahasa Indonesia** | [English](README.md)

# live-executor — perantara live Muse untuk navigasi visual

**Live executor agen personal Muse**: perantara lokal deterministik
(perantara live) yang memberi agen Muse mata dan refleks yang cepat —
persepsi frame terbaru, skeleton visual berupa persegi elemen
interaktif, pembelajaran habit, navigator state-machine, dan adapter
untuk Android (scrcpy/ADB), browser, HTTP/JSON, dan CLI. Muse
mengawasi; program ini menjalankan langkah playbook yang sudah
disetujui secara lokal dan mengeskalasi apa pun yang tidak dikenal
atau gated.

Kata kunci: Muse, agen personal Muse, agen AI, otomasi,
live-executor, navigasi visual, skeleton, habit, navigator,
state machine, Android, scrcpy, otomasi browser, Python.

## Perantara live global — kernel, daemon, adapter HTTP/CLI/browser/Android, supervisor

Program lokal deterministik yang menjalankan langkah playbook yang sudah
disetujui, memverifikasi tiap transisi, dan mengeskalasi ke Muse saat ada
yang tidak dikenal. Muse adalah supervisor (tujuan, batas, pengecualian);
program ini adalah mata dan refleks lokalnya. Penjelasan sederhana:
`ALUR.md`. Protokol tes perangkat nyata: `TESTING.md`. Rancangan besar + keputusan tiap tahap: `ARSITEKTUR.md`.

Inti global tidak terikat aplikasi apa pun: nama state, koordinat, popup,
dan aksi terlarang adalah data profil aplikasi (contoh:
`profiles/ak_bilibili.py`), bukan logika di kernel.

Jalankan (inti stdlib saja; modul Android butuh numpy, Pillow untuk
snapshot/atlas, libavcodec untuk decoder scrcpy, adb + scrcpy-server
untuk perangkat nyata):

    python3 -m unittest -v        # 364 test, ~3,3 menit (subprocess, Chromium nyata, jam nyata; fuzz 5000 kasus)
    python3 demo.py               # 5 skenario simulasi
    python3 bench.py              # menulis BENCHMARK.md (~30 s; --quick ~7 s)
    python3 bench_browser.py      # latensi BrowserAdapter (Chromium lokal + fixture loopback)

Test browser butuh Chromium lokal (`BROWSER_TEST_CHROME=/path/chrome`,
`LIVE_EXECUTOR_CHROME`, atau `chromium`/`google-chrome` di PATH); tanpa
Chromium test itu dilewati (skip dengan alasan), bukan dianggap lulus.

Android (20 Des 2026, terbukti di perangkat nyata, sesi terawasi):
- Fase A — pipa frame persisten scrcpy-server → decoder libavcodec
  per paket (`scrcpy_stream.py`): frame terbaru saja, frame lama dibuang,
  tanpa input; lulus gerbang fps/lag/restart.
- Fase B — refleks START dari frame nyata + settle popup dikenal dengan
  batas dismiss keras (maks 3, lalu eskalasi; insiden dismiss 67× sudah
  diperbaiki dan diregresi di test).
- Fase C — tur menu aman (missions/friends/squads/operators/terminal/
  base pada profil contoh) dengan verifikasi transisi tiap langkah.
- Fase D — rute main → mail → back tercatat sebagai habit; fast-path
  habit BELUM diaktifkan (baru pencatatan + test offline).
- `android_flow.py` — keputusan masuk sesi: resume dari state saat itu,
  launch hanya bila aplikasi terbukti belum berjalan, TIDAK ADA
  force-stop di alur rutin, state connecting/loading ditunggu sabar,
  unknown stabil = eskalasi dan berhenti.
- `skeleton.py` / `navigator.py` / `habit.py` / `perception.py` —
  persegi elemen interaktif berlabel fungsi/risiko/koordinat, refleks
  lokal hanya untuk risiko safe/reversible, buta = berhenti input dan
  eskalasi (tidak ada tap/back tebakan), gated/forbidden tidak pernah
  fast-path.
- Tier risiko navigasi (22 Des 2026): navigasi normal `safe`
  berjalan fast tanpa verifikasi berlapis, `reversible` verifikasi
  ringan, `gated`/`forbidden`/popup iklan tetap eskalasi.
- `uiautomator_probe.py` — probe offline XML UIAutomator aplikasi
  native menjadi skeleton persegi terklasifikasi risiko; game canvas
  terdeteksi `canvas_only`. Kandidat hasil buruan qre dicatat di
  `QRE-CANDIDATES.md`.
- `input_channel.py` — kanal input persisten: satu `adb shell`
  jangka panjang untuk tap/swipe/key, fallback hanya bila kanal mati
  sebelum perintah terkirim, ack timeout tidak di-retry (anti tap
  ganda), circuit breaker. Data real 22 Des 2026: ack bersih tetapi
  tidak lebih cepat dari spawn (p50 525,1 vs 495,7 ms); batch 3 tap
  satu shell 473-535 ms vs serial 1.079-1.712 ms.
- `stream_profile.py` — verifikasi transisi dari frame latest-frame,
  tier streaming adaptif, batch input aman, loading watcher. Hop menu
  nyata 591-1.625 ms dengan verdict `changed_unverified` (belum ada
  template tujuan). Stream cloud game Endfield via CloudMoon belum
  tercapai pada tes 22 Des 2026 karena iklan/redirect; rewarded ad
  ditunggu selesai lalu Back, redirect langsung Back.
- `micro_playbook.py` — rencana aman 1-5 langkah dari supervisor,
  divalidasi terhadap skeleton (gated/forbidden/popup iklan menolak
  seluruh rencana), dijalankan lokal oleh Navigator, divergensi
  layar = berhenti + eskalasi tanpa tap tambahan.
- `android_adapter.py` — latest-frame buffer, klasifikasi template ROI
  + debounce, allowlist tap/swipe/key (BACK/HOME), cek ulang state
  sebelum act, runner ADB argv tetap.
- `android_live.py` — atlas state + monitor event, sumber frame
  screenrecord/ffmpeg (jalur lama; jalur utama kini scrcpy_stream).
- `profiles/ak_bilibili.py` — contoh profil aplikasi. Atlas/skeleton
  JSON hasil pemetaan perangkat tertentu tidak disertakan; buat sendiri
  untuk perangkatmu. Skrip sesi perangkat juga tidak disertakan.
- `playbooks/android-test.json` + `android-test-back.json` — contoh
  playbook tes Settings; template wajib dikalibrasi sendiri.

Daemon + CLI:

    python3 daemon.py --socket /tmp/le-$UID/d.sock --state-dir ~/.local/state/live-executor &
    python3 cli.py --socket /tmp/le-$UID/d.sock status
    python3 cli.py --socket ... run demo.json --sim happy --wait     # exit 0 = goal, 3 = bukan goal
    python3 fixture_web.py --port 0 &                               # mencetak "PORT <n>"
    python3 cli.py --socket ... run browser-job.json --browser http://127.0.0.1:<n>/ --wait
    python3 cli.py --socket ... run browser-job.json --browser http://127.0.0.1:<n>/v/login/ --wait  # -> sensitive
    python3 cli.py --socket ... events --since 0 --follow
    python3 cli.py --socket ... escalations
    python3 cli.py --socket ... resolve esc-XXXXXXXXXXXX --abort --note "alasan"

(Default socket: `$LIVE_EXECUTOR_SOCKET`, lalu `$XDG_RUNTIME_DIR/live-executor/daemon.sock`,
lalu `/tmp/live-executor-<uid>/daemon.sock`.)

## Isi

Tahap 1 (simulasi):
- `kernel.py` — `Executor` + kontrak data (`Observation`, `Action`,
  `ActResult`, `Transition`, `RunResult`), jam suntikan.
- `playbook.py` — loader JSON ketat + validator semantik.
- `adapters.py` — `SimulatedAdapter`. `demo.py`, `playbooks/demo.json`.
- `test_kernel.py`, `test_playbook.py` — 77 test.

Tahap 2 (19 Des 2026):
- `http_adapter.py` — `HttpJsonAdapter`, adapter nyata pertama (kontrak
  wire lengkap di docstring). `GET /state` → `Observation`, `POST /actions`
  `{kind, target, args, request_id, if_state}` → `ActResult`.
- `fixture_server.py` — server HTTP stdlib (loopback saja) dengan state
  machine job/wizard dan injeksi fault lewat query/header/env/`/_control`;
  `FixtureProcess` menjalankannya sebagai subprocess pada port ephemeral.
- `playbooks/http-job.json` — playbook untuk fixture tersebut.
- `perception.py` — frame grayscale, parser PPM P6/PGM P5, downsample,
  aHash/dHash, diff mean-abs, sidik ROI (mean/std/dHash), classifier
  template ROI dengan confidence-margin, debouncer K frame.
- `test_http_adapter.py` (33 test), `test_perception.py` (27 test).
- `bench_http.py` — benchmark HTTP lama (digantikan `bench.py`, tetap jalan).

Tahap 3 (19 Des 2026):
- `daemon.py` — daemon HTTP/JSON di atas Unix socket. Endpoint, spesifikasi
  adapter, dan jaminan lengkap di docstring modul.
- `cli.py` — klien + CLI (`status`, `events`, `run`, `runs`, `stop`,
  `escalations`, `resolve`).
- `cli_adapter.py` — `CliJsonAdapter`: adapter API/CLI lokal nyata lewat
  subprocess. `fixture_cli.py` — fixture CLI dengan file state + fault.
- `kernel.py` — tambahan kecil: hook `on_event` (event live ke daemon).
  `http_adapter.parse_state_payload` — parser payload bersama HTTP/CLI.
- `test_daemon.py` (38), `test_cli_adapter.py` (30), `test_fuzz.py` (4,
  termasuk 5000 kasus acak + 2 test mutan), +3 test `on_event` di `test_kernel.py`.
- `bench.py` -> `BENCHMARK.md`.

Tahap 4 (19 Des 2026):
- `cdp.py` — klien Chrome DevTools Protocol lewat `--remote-debugging-pipe`
  (socketpair Unix, pesan JSON dipisah NUL, sesi halaman `flatten`), sinkron
  tanpa thread pembaca, tenggat total per operasi, pesan masuk terpotong tetap
  utuh di buffer, pesan keluar terpotong menutup transport, balasan basi dan
  event sesi asing dibuang. (Review tahap 4 mengganti klien WebSocket/port TCP.)
- `browser_adapter.py` — `BrowserAdapter` (Chromium headless lokal) +
  `ChromiumProcess`. Kontrak lengkap di docstring modul.
- `fixture_web.py` — server HTTP loopback dengan alur home → form → loading →
  review → done dan 24 varian fault lewat path `/v/<varian>/`; preset
  `FIXTURE_WEB_STATE_RULES` / `FIXTURE_WEB_ACTIONS` (registry kode).
- `playbooks/browser-job.json`.
- `daemon.py` — tipe adapter `browser` profil `fixture_web` (registry kode),
  Chromium dijalankan setelah lease didapat. `cli.py run --browser URL`.
- `supervisor.py` — supervisor awal untuk Muse (API + CLI JSON-lines).
- `playbook.py` — `captcha_required` masuk jaring pengaman sensitif bawaan.
- `test_browser_adapter.py` (40, Chromium nyata), `test_supervisor.py` (19),
  `test_daemon.py` (43 total). `bench_browser.py`.

Tahap 5–6 (20 Des 2026, Android):
- `perception.py` — tambahan CellGrid diff, DynamicMask area dekoratif,
  TimeDebouncer; OCR sparse, bukan tiap frame.
- `skeleton.py`, `habit.py`, `navigator.py`, `android_flow.py`,
  `scrcpy_stream.py`, `android_live.py`, `android_adapter.py`,
  `confusion_atlas.py`, `profiles/` — lihat ringkasan Android di atas.
- `test_android_adapter.py` (21), `test_android_flow.py` (14),
  `test_android_live.py` (3), `test_frame_flow.py` (8),
  `test_scrcpy_stream.py` (10), `test_skeleton_habit_navigator.py` (17),
  `test_attention.py` (4).

## BrowserAdapter: yang terbukti test (Chromium headless nyata, fixture loopback)

Efek diverifikasi dari sisi server fixture (halaman yang diminta, event
klik/input yang dilaporkan halaman), bukan dari klaim adapter. Setiap test
memeriksa proses Chromium dan profil sementara sudah hilang setelah close.

| Skenario (varian fixture) | Hasil |
|---|---|
| Alur 7 langkah blank → home → form_empty → form_filled → loading → review → done | `goal`; server melihat home, form, loading, review, done; klik start/next/confirm; satu input 12 karakter |
| Popup DOM `role=dialog` saat masuk form (`popup`) | interrupt `popup_notice` → klik `#notice-close` → `goal` |
| `alert()` saat review dimuat (`jsalert`) | state `js_dialog` → `Page.handleJavaScriptDialog` → `goal` |
| Field password / kartu `cc-number` / penanda CAPTCHA | `sensitive` (`login_required` / `payment_required` / `captcha_required`), `available_actions=()`, confirm/login tidak pernah diklik |
| Field password di iframe same-origin (`iframe_login`), di open shadow root (`shadow_login`), password kustom `type=text` + `-webkit-text-security` (`textsec_login`) | `sensitive` `login_required`, confirm tidak pernah diklik (sebelum review tahap 4: ketiganya lolos sampai `goal`) |
| iframe `sandbox` (origin buram) berisi field password (`xframe`) | `unknown_state`, facts.error `opaque_frame`, confirm tidak diklik (frame yang isinya tidak bisa diperiksa tidak pernah dianggap aman) |
| Teks rahasia di `contenteditable` / `role=textbox` (`editable`) | tidak muncul di facts; elemennya dilaporkan dengan `type` saja |
| Halaman mencoba fetch/img/iframe/WebSocket ke port loopback lain (`probe`, kanari dengan kontrol positif) | 0 koneksi ke kanari (LNA) |
| Tombol hilang / dua elemen `#next` / lapisan transparan menutupi tombol | `act_failed` `element_missing` / `element_ambiguous` / `element_covered`, tanpa klik |
| Halaman cocok dua state_rule (`ambistate`) | `unknown_state`, facts.error `ambiguous` |
| Isi halaman berganti antara observe dan act (`race`) | act ditolak tanpa efek, tidak ada event input |
| Popup muncul antara observe dan act (`popup_late`) | ditolak `state_changed` (sekarang `popup_notice`); dengan rule_state `popup_notice` pun aksi ke elemen di luar dialog ditolak `dialog_blocks` |
| Dialog JS terbuka lalu klik DOM diminta | ditolak tanpa klik; tutup dialog hanya dengan rule_state `js_dialog` |
| Server tidak membalas navigasi (`hang`) | `unknown_state`, facts.error `navigating`, < 6 s |
| Skrip halaman berputar terus (`busy`) | `unknown_state`, facts.error `timeout`; close() < 5 s |
| Koneksi diputus server (`navfail`) / pindah ke origin luar (`offsite`) | `unknown_state` (`navigation_error`), tidak ada request ke luar |
| Aksi di luar allowlist / nama asing | ditolak, jumlah panggilan CDP tidak bertambah |
| URL navigasi di luar allowlist, `javascript:`, `file:`, `data:`, kredensial di URL, port lain, `chrome://` | ditolak saat konstruksi, Chromium tidak dijalankan |
| Konfigurasi tidak aman (origin non-loopback, remote tanpa sandbox, kunci asing, kind asing, teks multi-baris, dialog `accept: true` tanpa `message_contains`) | `ValueError` |
| `type` ke field yang namanya sensitif (`#email`) | ditolak `sensitive_field`, tanpa input |
| facts setelah mengetik | tanpa nilai input; URL tanpa query |
| Kontrak | seq +1 per observe (termasuk gagal/sesudah close), captured_at tidak mundur dan di dalam jendela panggilan, sent_at di jendela act, observe sesudah act = bukti kausal |
| Grup proses Chromium dibunuh dari luar / `Page.crash` | `unknown` (`browser_exited`/`connection` / `target_crashed`), act ditolak, kernel eskalasi |
| close() dua kali, dari thread lain saat observe macet (timeout adapter 5 s) | thread kembali < 4 s, proses + profil hilang |
| Chromium tidak ada / langsung keluar | `BrowserStartError`, direktori sementara dibersihkan |
| Proses Chromium | tidak ada socket TCP LISTEN (kontrol positif untuk detektornya), `--remote-debugging-pipe`, tidak ada `DevToolsActivePort` |
| Daemon root | semua proses Chromium ber-uid `DEFAULT_BROWSER_UID` (61001), tanpa `--no-sandbox`, renderer di pid namespace sandbox dengan filter seccomp-bpf tambahan; uid 0 / 65534 / pemilik biner Chromium ditolak |
| Unduhan | tidak ada berkas tertulis di profil; kontrol positif: setelah `allow`, berkas yang sama terdeteksi (perilaku default build ini MENYIMPAN ke `home/Downloads`) |
| Proses induk adapter di-SIGKILL (tanpa close) | Chromium keluar sendiri < 5 s (pipa EOF); `sweep_stale_profiles()` tidak menyentuh profil yang pemiliknya hidup, menghapus yang yatim |

Lewat daemon (`test_daemon.TestBrowserDaemon`): `cli.py run --browser` → goal
dengan event `adapter_started`, target `browser:fixture_web:127.0.0.1:<port>`;
varian login → eskalasi `sensitive`, target ditahan (409) sampai resolve,
confirm tidak pernah diklik; 15 spesifikasi tidak valid (kunci asing,
state_rules/actions dari klien, profil tak dikenal, `localhost`, non-loopback,
https, tanpa port, query, kredensial, path di luar profil, timeout_s > 1,5)
→ 400 tanpa lease dan tanpa proses Chromium. `test_daemon.TestRestart`: daemon
di-SIGKILL saat run browser berjalan → Chromium keluar sendiri, restart menyapu
profil yatim (event `browser_profiles_swept`) dan menandai run aborted.
`TestShutdownAdapterBerat`: shutdown menutup adapter yang thread run-nya masih
di `start()` (sebelumnya Chromium bisa hidup lebih lama dari daemon).

### Flag Chromium (alasan masing-masing)

| Flag | Alasan |
|---|---|
| `--headless=new`, `--user-data-dir=<tmp>/data/profile`, `--disk-cache-dir=<tmp>/data/cache` | headless, profil baru terisolasi per adapter |
| `--remote-debugging-pipe` | DevTools TANPA port TCP: fd 3/4 = satu ujung socketpair Unix milik adapter (dipetakan oleh trampolin Python `-I -S` setelah fork/exec, tanpa `preexec_fn`). Proses lain dan halaman tidak punya jalur ke DevTools; induk mati → EOF → Chromium keluar |
| (tanpa `--no-sandbox`) | daemon root menjalankan Chromium sebagai uid khusus tak berakun (`DEFAULT_BROWSER_UID` = 61001, `Popen(user=, group=, extra_groups=[])`), sehingga sandbox namespace + seccomp-bpf aktif. BUKAN `nobody`: di sebagian lingkungan biner Chromium milik nobody. `--no-sandbox` hanya bila diminta eksplisit (`no_sandbox=True`) dan tidak boleh digabung `allow_remote`. Bila sandbox tidak bisa jalan, start GAGAL (tidak jatuh diam-diam ke `--no-sandbox`) |
| `--hatch-webgl-allowed-domains-file/-sha256` | build Muse Browser ini menolak start tanpa kebijakan domain WebGL; adapter memberi daftar KOSONG (WebGL ditolak di semua domain) |
| `--ip-address-space-overrides=<host:port>=public` | build ini menerapkan Local Network Access pada navigasi top-level sehingga loopback ditolak (`ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS`), bahkan dari about:blank; menonaktifkan fitur LNA tidak berpengaruh. Hanya host:port origin allowlist yang ditandai; port loopback lain tetap dilindungi LNA |
| `--proxy-server=http://127.0.0.1:9` | lapisan kedua: semua trafik non-loopback ke port mati (loopback otomatis di-bypass) |
| `--disable-extensions --disable-component-update --disable-background-networking --disable-sync --disable-default-apps --no-first-run --no-default-browser-check --disable-crash-reporter --disable-breakpad` | tanpa trafik latar/ekstensi/laporan crash |
| `--password-store=basic` | jangan menyentuh keyring OS |
| `--window-size=1280,800` | viewport deterministik untuk cek elemen tertutup |

Env proses Chromium minimal (PATH, LANG, HOME/XDG/TMPDIR di direktori
sementara); env daemon tidak diwariskan. Kebijakan `/etc/.../policies`
sistem tidak diubah. Direktori sementara: luar milik daemon (0711, berisi
`owner.json`, `chrome.log`, kebijakan WebGL), `data/` milik uid browser (0700).
Unduhan ditolak lewat `Browser.setDownloadBehavior` (gagal = start gagal).

### supervisor.py (Muse)

    python3 supervisor.py --socket S run browser-job.json --browser http://127.0.0.1:<n>/ --decide-stdin
    # stdout JSON-lines: run_started, summary, decision_request {escalation: paket}
    # stdin  satu baris: {"escalation_id": "esc-…", "decision": "abort"|"handled", "note": "…"}
    # stdout: resolved | decision_rejected (eskalasi tetap terbuka)
    python3 supervisor.py --socket S pending | show ESC_ID
    python3 supervisor.py --socket S decide ESC_ID --decision abort --note "…" [--expect-code sensitive]
    python3 supervisor.py --socket S decide --decision-file keputusan.json

Cara Muse memakainya: mulai run lewat `run` (atau `follow RUN_ID` untuk run
yang sudah ada); supervisor berhenti sendiri saat goal (exit 0) atau eskalasi
(exit 3, paket di `summary.escalation`). Muse membaca paket (kode, state,
alasan, observasi terakhir tersaring, transisi, aksi terakhir), memutuskan,
lalu mengirim keputusan eksplisit lewat stdin / file / `decide`. Keputusan
wajib menyebut `escalation_id` yang persis; `handled` wajib note; keputusan
untuk eskalasi lain / yang sudah di-resolve / berkode lain (`--expect-code`)
ditolak (exit 7 atau `decision_rejected`). Supervisor tidak pernah me-resolve
sendiri, tidak me-retry, dan tidak memulai run baru — itu keputusan Muse.
File keputusan wajib file biasa milik uid ini, bukan symlink, tidak bisa
ditulis grup/lainnya, ≤ 4 KiB. Untuk state sensitif, keputusan tetap milik
pengguna; supervisor tidak pernah memasukkan kredensial.

Terbukti di `test_supervisor.py`: ringkasan goal (event run_started…
run_finished, JSON-able), eskalasi sensitif tetap terbuka setelah follow +
pending dan target ditahan, tidak ada `escalation_resolved` di log tanpa
keputusan; parse keputusan ketat (9 bentuk salah); abort/handled eksplisit;
kode tidak cocok ditolak tanpa resolve; EOF stdin / id salah / file 0666 /
symlink / file tidak muncul → tidak resolve; loop subprocess nyata (paket →
jawaban stdin → resolved, exit 5); follow tenggat habis → `timeout`; loop
browser nyata: varian login → paket `login_required` → abort eksplisit.

## Daemon: yang terbukti test

| Perilaku | Bukti (test_daemon.py) |
|---|---|
| Socket 0600, dir induk 0700, log 0600; dir induk yang bisa ditulis orang lain ditolak | `TestSocket` |
| Socket basi diganti, file bukan-socket tidak ditimpa, daemon kedua (socket/state dir sama) ditolak | `TestSocket` |
| Playbook di luar playbook-root / bukan .json / capabilities tidak cocok / adapter tak dikenal / kunci asing / JSON duplikat kunci / body > 64 KiB → 400/413, tanpa lease tertinggal | `TestValidasi` |
| Event kernel live: `run_started` → `kernel` (mulai…selesai) → `run_finished`, semua dengan run_id + sha256 playbook | `TestRun` |
| Long-poll kembali saat event datang (bukan setelah wait penuh); kosong setelah wait; kursor bertahap tanpa lompatan; kursor di depan head; ring terpotong → `truncated` | `TestEvents` |
| JSONL seq 1..N tanpa lubang, isi sama dengan /events | `TestEvents` |
| Satu run aktif per target (409), target lain paralel, flock menolak daemon kedua yang berbagi lease-dir | `TestLease` |
| Target dari run yang eskalasi ditahan sampai resolve | `TestLease`, `TestRestart` |
| Stop: run berhenti < 1 s, status `stopped`, lease lepas; stop run selesai → 409 | `TestStop` |
| Shutdown: run aktif dihentikan dan dicatat, socket dihapus, `daemon_stopped` terakhir | `TestStop` |
| Resolve abort/ditangani, dua kali → 409, body salah → 400 | `TestEskalasi` |
| SIGKILL saat run berjalan → restart: run `aborted/daemon_restart`, eskalasi dibuka, target ditahan, TIDAK ada event kernel baru untuk run itu, seq berlanjut, log lama tetap prefiks (append-only), baris terpotong dilewati + dicatat | `TestRestart` |
| SIGTERM → exit 0, socket hilang, restart tanpa abort | `TestRestart` |
| Adapter HTTP fixture dan CLI fixture nyata lewat daemon → goal; login_required → sensitif, submit tak terkirim | `TestAdapterNyata` |
| cli.py subprocess: alur lengkap, kode keluar 0/1/2/3 | `TestCliTool` |

## CliJsonAdapter: yang terbukti test (subprocess nyata)

| Skenario | Hasil |
|---|---|
| Jalur mulus (playbook http-job dipakai ulang) | `goal`, 3 aksi diterapkan, tiap aksi membawa `--if-state` |
| argv string shell / relatif / bukan executable / NUL / nama aksi aneh | ditolak saat konstruksi |
| Aksi di luar allowlist, rule_state berisi karakter aneh | ditolak **tanpa spawn proses** |
| Prasyarat gagal (exit 3) | `ok=False` "ditolak tanpa efek", state tidak berubah |
| Status hang 20 s, timeout 0,3 s | `unknown(timeout)` < 1 s; run → `unknown_state` (bukan `wedged`) |
| Cucu proses memegang pipa | seluruh grup dibunuh, cucu terverifikasi mati |
| Aksi hang | `ok=False` "efek tidak diketahui" < 1 s |
| Exit ≠ 0, JSON rusak, output 500 KB, file state hilang | `unknown` dengan kode `exit_status`/`bad_json`/`too_large` |
| confidence 0,5 / snapshot basi 5 s | `low_confidence` / `stale`, tanpa aksi |
| login_required | `sensitive`, `submit` tak pernah dijalankan |
| Aksi tanpa efek | `no_transition` setelah 1 retry |
| seq status mundur (lingkungan di-reset) | satu `server_seq_regressed`, lalu pulih |
| Env daemon berisi variabel rahasia | tidak terlihat oleh proses anak (env minimal + eksplisit) |
| facts `session_token`/`password`, stderr | disaring / stderr tidak pernah masuk detail |
| `close()` saat perintah berjalan; macet > batas kernel | proses dibunuh < 1 s; `wedged` lalu pulih setelah close |

## Fuzz invarian (test_fuzz.py)

Playbook acak valid (1–5 state rantai, rule tunggu, retry, expect ganda,
popup interrupt) × lingkungan acak dengan fault (aksi tanpa efek/salah/ke
state tak dikenal/sensitif, act gagal/exception/sent_at cacat, observasi
unknown/keyakinan rendah/beku/lag di atas ambang basi/exception/cacat,
popup acak, tunggu terlalu lambat), FakeClock. Lingkungan sekaligus oracle
yang memeriksa setiap `act()` saat terjadi. Invarian I1–I10 (docstring
modul): tidak pernah act atas observasi basi / keyakinan rendah / unknown /
sensitif / rule_state yang bukan state teramati; aksi selalu anggota rule
dan allowlist; jumlah aksi ≤ batas; selalu goal/eskalasi dalam deadline;
goal hanya dengan bukti kausal segar.

- Default 5000 kasus (~5 s); `FUZZ_RUNS`, `FUZZ_SEED` bisa diatur, seed
  kasus gagal dicetak. Saat pengembangan: 3 × 20.000 kasus (seed
  20261219, 1, 777) → 0 pelanggaran; sebaran hasil ~17 % goal, sisanya
  tersebar di 18 kode eskalasi.
- Oracle tidak kosong: kernel mutan yang mengabaikan confidence atau
  mengabaikan basi tertangkap (I3 / I4). Pembekuan stream sendirian
  ternyata sudah tertahan kausalitas (`no_post_action_observation`), jadi
  fault lag > ambang basi ditambahkan agar mutan basi bisa tertangkap.

## Angka benchmark (ringkas; lengkap di BENCHMARK.md)

Mesin pengembangan (4 vCPU AMD EPYC, Python 3.12.3), 19 Des 2026, fixture lokal saja:

| Metrik | p50 | p95 | p99 |
|---|---|---|---|
| Overhead kernel per langkah (act→act, transisi instan) | 0,17 ms | 0,30 ms | 0,52 ms |
| Keputusan captured_at → act: sim / HTTP / CLI | 0,09 / 0,28 / 52 ms | 0,17 / 0,35 / 54 ms | 0,28 / 0,42 / 56 ms |
| Transisi aksi terkonfirmasi → state baru teramati: HTTP / CLI | 0,89 / 52 ms | 1,03 / 54 ms | 1,12 / 56 ms |
| Eskalasi: observasi sensitif → event diterima klien long-poll | 1,8 ms | 2,4 ms | 3,0 ms |
| RTT GET /status (Unix socket) | 0,53 ms | 0,76 ms | 1,18 ms |
| Append event JSONL tanpa / dengan fsync (overlayfs) | 0,014 / 20 ms | 0,019 / 24 ms | 0,031 / 26 ms |
| Perception: sidik ROI 300×80 dari 1080p / classify 160×120 | 1,3 / 2,5 ms | 1,4 / 2,9 ms | 1,6 / 3,0 ms |

BrowserAdapter (`python3 bench_browser.py`, mesin yang sama, 19 Des 2026,
Chromium headless lokal + fixture_web loopback — BUKAN situs nyata):

| Metrik | n | p50 | p95 | maks |
|---|---|---|---|---|
| Start Chromium + sambung CDP (pipa, uid 61001, sandbox) | 11 | 528 ms | 561 ms | 561 ms |
| `observe()` steady state (snapshot DOM + klasifikasi) | 300 | 2,45 ms | 2,79 ms | 5,3 ms |
| act `type` → state baru teramati | 10 | 10,1 ms | 50,9 ms | 50,9 ms |
| Run penuh browser-job, 7 langkah (termasuk loading fixture 0,3 s) | 5 | 777 ms | 787 ms | 787 ms |

Observe pertama setelah navigasi lebih mahal (~50–100 ms: isolated world
baru + kompilasi skrip snapshot). Diukur saat review: pipa vs port TCP tidak
berbeda (~0,38 s keduanya, root); sandbox menambah ~40 ms. Uid non-root tanpa
salinan cache fontconfig menambah ~1,4 s per start (cache sistem 0660 root
tidak terbaca, jadi dibangun ulang) — karena itu cache sistem disalin ke
direktori cache milik run. Observe sedikit lebih mahal dari sebelum review
(+~0,5 ms) karena penelusuran shadow root/iframe untuk sinyal sensitif.

Cek perangkat nyata (26 Des 2026; Redmi 13C/Android 13/MIUI, Muse Bridge
0.2.5, hanya Android Settings, VM → CONNECT proxy Tailscale → forwarder
lokal → Wireless debugging, daemon lewat `adb reverse`): median
`adb shell echo` 640 ms (n=10), ping daemon 714 ms (n=10), layout/state
708 ms dengan payload 3.595 byte (n=10), JPEG daemon 540×1200 median
1.297 ms sekitar 69 KB (n=5), berbanding screenshot PNG penuh median
29,7 detik lewat `exec-out` dan 10,1 detik lewat `screencap` + `adb pull`
sekitar 1,524 MB (masing-masing n=3). Rencana lokal tiga aksi (tap teks +
wait + Back) kembali median 753 ms (n=3). Biaya dominan adalah RTT jalur
jarak jauh sekitar 0,64–0,71 detik, bukan ukuran payload; rencana/batch
lokal dan layout/event/JPEG kecil menghindari RTT serta transfer frame penuh
di tiap langkah. Satu afirmasi sukses dengan `running`→`executed` lokal
471 ms; percobaan terprogram lain timeout setelah rel auto-collapse.
Recording menangkap 23 event, Shadow memberi "Would run" (ACT 0,89), dan
dua run storyboard tereskalasi aman tanpa tap buta. Ini satu
perangkat/jalur, bukan jaminan kecepatan di HP, jaringan, aplikasi, atau
game lain. Tabel dan batas lengkap: BENCHMARK.md §6.

Maks terukur overhead kernel 32 ms (ekor penjadwal/GC; terlihat di
BENCHMARK.md). CLI didominasi spawn interpreter Python (~50 ms per
perintah). `--fsync` menambah ~20 ms per event di filesystem ini, sehingga
memperlambat loop kernel secara nyata — default mati.

## Yang ditegakkan kernel (tahap 1, masing-masing punya test)

| Perilaku | Kode eskalasi |
|---|---|
| Observasi basi (di awal, saat verifikasi, dan sebelum kirim aksi) | `stale` |
| Kausalitas: bukti transisi wajib `captured_at >= sent_at` | `no_post_action_observation`, `race_before_act` |
| State tak dikenal / keyakinan rendah (opsional `unknown_grace_s`) | `unknown_state`, `low_confidence` |
| State sensitif (playbook + bawaan), berapa pun confidence-nya | `sensitive` |
| State dikenal tapi tidak di `expect` | `unexpected_state` |
| observe/act macet (thread, waktu nyata) → executor terkunci sampai pulih | `wedged` |
| Exception adapter / `ok=False` / ActResult cacat | `observe_error`, `act_error`, `act_failed`, `bad_act_result` |
| Observasi cacat: tipe, masa depan, seq/captured_at mundur | `bad_observation` |
| Retry hanya `retry_safe`, hanya bila terbukti tidak berubah | `no_transition` |
| Rule tunggu, deadline, `max_steps`, `max_visits`, interrupt bersarang | `wait_exceeded`, `deadline`, `max_steps`, `max_visits`, `interrupt_depth` |

## HttpJsonAdapter: perilaku yang terbukti test (subprocess nyata)

| Skenario (fault fixture) | Hasil |
|---|---|
| Jalur mulus | `goal`; server menerima 3 aksi berurutan, masing-masing dengan `if_state` |
| `loading` transien 0,3 s / 0 s (terlewat di antara polling) | `goal` dua-duanya (`expect` home = loading **atau** wizard_details) |
| Latensi 150 ms | `age_s` dari server dikurangkan: `captured_at <= t_terima - 0,14` |
| Popup saat masuk wizard | interrupt ditangani (`dismiss_popup`), lalu `goal` |
| State berubah antara observe dan act | server menolak 409 karena `if_state`; tanpa efek |
| HTTP 500 terus / 3× dengan `unknown_grace_s=1` | `unknown_state` tanpa aksi / ditoleransi → `goal` |
| HTTP 500 pada aksi | `act_failed` |
| Hang `/state`, timeout adapter 0,3 s < kernel 1 s | `unknown_state` (`error=timeout`) dalam < 0,9 s |
| Hang `/state`, timeout adapter 5 s > kernel 0,3 s | `wedged`; `close()` memutus socket, thread kembali < 1 s, run berikut `pulih` |
| Hang `/actions` | `act_failed`, teks "efek tidak diketahui" |
| Server dibunuh / port tanpa pendengar / koneksi diputus | `unknown` `error=connection`; `act` → "tidak terkirim" |
| Snapshot basi 5 s (umur jujur) | `stale`, tanpa aksi |
| JSON rusak, payload cacat, confidence 0,5 | `unknown_state` / `low_confidence` |
| `login_required` muncul | `sensitive`, `available_actions=()`, `submit` tak pernah dikirim |
| Aksi diterima tanpa efek | `no_transition` setelah 1 retry (`retry_safe`) |
| Aksi di luar allowlist adapter / nama asing | ditolak **tanpa request jaringan** |
| facts berisi `session_token`/`password` | diganti `<disaring>` |
| Kontrak | seq naik tiap panggilan (termasuk gagal), `captured_at` tidak mundur, snapshot lebih tua → `out_of_order`, seq server mundur → `server_seq_regressed` sekali lalu pulih, `close()` idempoten, non-loopback/https/kredensial di URL/header injection ditolak |

Keputusan `captured_at`/`sent_at` (alasan lengkap di docstring
`http_adapter.py`):
- `captured_at = t_terima − age_s`. Galat sisa = waktu transit respons ke
  arah "terlalu segar" (sub-ms di loopback).
- `sent_at` = saat respons POST diterima (aksi pasti sudah diterapkan),
  bukan saat byte pertama dikirim. Lebih lambat, tapi aman untuk kausalitas.
- Bila server mengirim `seq` di `/state` dan di respons aksi, kausalitas
  dikoreksi persis lewat nomor versi, tidak bergantung jam.

Angka `bench_http.py` (mesin pengembangan, loopback, 19 Des 2026): `observe()` p50
0,63 ms / p95 ~0,9 ms; run http-job penuh (3 aksi, timer fixture 0) p50
~7 ms. Ini overhead kernel+HTTP terhadap fixture lokal, BUKAN benchmark
aplikasi/perangkat nyata.

## Perception: yang terbukti test (frame sintetis 160×120)

- Classifier benar pada 3 layar × 15 seed noise ±4 dengan confidence
  minimum ≥ 0,85 (terukur 0,986). Di luar test: noise ±6/±8/±12 →
  confidence turun ke 0,8/0,7/0,5 tanpa satu pun salah label (akan jadi
  `low_confidence` di kernel, bukan salah aksi).
- Contoh negatif → `unknown` (confidence 0): noise acak, abu-abu rata,
  layar terbalik, layar tanpa elemen kunci, satu ROI berubah, kecerahan
  +30, resolusi berubah (tanpa exception).
- Dua template hampir sama → `unknown` "ambigu"; runner-up dekat →
  confidence < 0,85.
- Debouncer: state baru hanya setelah K frame sama; selama transisi
  melapor `unknown` (bukan state lama); kedip tidak pernah stabil.
- Dua penyesuaian dari pengukuran: zona mati std (`std_deadband=3`) untuk
  ROI datar, dan ambang dHash (`hash_threshold=2`) agar sel yang nilainya
  seri tidak berbalik bit karena noise pembulatan.

## Batas jujur

- Kernel: `do` berisi beberapa aksi dikirim tanpa verifikasi di antaranya;
  batas waktu observe/act memakai waktu nyata; thread macet hanya
  diisolasi, tidak dibunuh.
- HTTP: hanya http:// loopback (remote butuh `allow_remote=True`), tanpa
  TLS/keep-alive/redirect/retry transport. `timeout_s` adapter wajib
  diatur lebih kecil dari `observe_timeout_s`/`act_timeout_s` playbook; kalau
  tidak, hasilnya `wedged`, bukan `unknown`. `ActResult` hanya punya
  `ok` biner: "mungkin sudah diterapkan" dilaporkan sebagai `ok=False` +
  teks; kernel belum membedakannya. Server yang berbohong soal `age_s`
  atau `seq` tidak bisa dideteksi. Popup yang muncul tepat di antara
  observe dan act membuat aksi ditolak 409 → eskalasi `act_failed` (aman,
  tapi belum ditangani sebagai interrupt).
- Fixture: satu server sintetis, bukan aplikasi nyata.
- Perception: Python murni, tersambung ke pipa frame Android; untuk
  adapter lain belum ada sumber frame. Hanya layar bertata letak tetap
  dengan frame referensi;
  tidak ada OCR, template matching bergeser, atau invariansi
  skala/kecerahan. Biaya terukur di 1080p: parse P6→gray ~380 ms, diff
  seluruh frame ~170 ms, dHash seluruh frame ~14 ms, sidik ROI 300×80
  ~1,4 ms. Kerjakan pada ROI; jalur numpy opsional bisa ditambahkan nanti.
- Daemon (tahap 3): log tidak dirotasi dan dibaca penuh saat restart;
  default tanpa fsync (tahan crash proses, belum tentu tahan mati
  listrik), `--fsync` ~20 ms per event. Kontrol akses hanya "uid sama"
  (SO_PEERCRED, Linux). Tidak ada resume: resolve hanya mencatat keputusan
  dan melepas target. Identitas target berbasis string
  (`localhost` ≠ `127.0.0.1`). Preset HTTP menerima base_url loopback apa
  pun dari klien. Registry adapter tetap di kode (sim, http fixture_job,
  cli fixture_job). Hook `on_event` sinkron: setiap event kernel menunggu
  satu append log.
- CLI adapter: satu proses per observasi (~50 ms dengan interpreter
  Python) — tidak cocok untuk polling cepat. `captured_at` konservatif
  (saat spawn).
- Fuzz: lingkungan sintetis + FakeClock; jalur macet/hang diuji terpisah
  dengan waktu nyata. Oracle I4 memeriksa observasi terakhir yang
  dikembalikan adapter (sama dengan dasar keputusan pada kernel sekarang).
- Browser (tahap 4): yang terbukti HANYA Chromium headless lokal
  terhadap fixture loopback sintetis. Belum diuji pada situs nyata, login,
  akun, iframe lintas origin, shadow DOM, SPA berat, unduhan, atau tab/jendela
  baru (window.open tidak dilacak; hanya target halaman pertama yang
  dikendalikan). Klik/ketik lewat DOM di isolated world (isTrusted=false,
  tanpa user activation) demi atomisitas cek+aksi; situs yang menuntut event
  tepercaya belum didukung. Nama aksesibel adalah pendekatan ARIA, bukan
  komputasi accessible-name lengkap; accessibility tree CDP belum dipakai.
  Deteksi sensitif berbasis penanda (field password/autocomplete/teks
  disamarkan, pola nama field kartu/password/OTP, penanda/teks CAPTCHA, kata
  kunci pesan dialog) di dokumen, open shadow root, dan iframe same-origin:
  closed shadow root, canvas, gambar teks, atau halaman yang menyamarkan
  semua penanda tidak terdeteksi; aksi yang secara semantik membayar/menghapus
  tanpa field apa pun hanya bisa dicegah lewat playbook. Heuristik nama field
  bisa terlalu luas (lebih banyak eskalasi, bukan lebih sedikit). Frame
  terlihat yang tidak bisa dibaca (lintas-origin, sandbox, error) selalu
  `unknown(opaque_frame)`: sengaja ketat, akan menghalangi situs nyata
  dengan iframe iklan/embed sampai ada kebijakan per frame.
- Browser: sandbox aktif dengan uid khusus (61001) — renderer exploit kini
  terkurung sandbox + uid tanpa berkas, bukan root. Sisa batas: proses
  browser (bukan renderer) tidak ter-sandbox; semua adapter berbagi uid itu
  (pelolos sandbox bisa mengganggu/membunuh Chromium run lain dan bisa
  meninggalkan proses yang tidak menyebut direktori profil — kill() hanya
  menyapu grup proses + proses yang menyebut direktori); uid dipilih
  konvensi, bukan dibuat (tidak ada useradd), jadi admin wajib memastikan uid
  itu tidak dipakai. Sandbox terverifikasi hanya di lingkungan pengembangan (userns di dalam
  container); host dengan userns dibatasi AppArmor akan gagal start.
- Browser: `allow_remote` belum berguna: proxy blackhole memblokir semua
  trafik non-loopback, termasuk origin remote yang diizinkan (sengaja; situs
  nyata belum didukung).
- Browser: navigate = cek prasyarat lalu `Page.navigate` (dua langkah, tidak
  atomik). Selama navigasi lintas-dokumen tertunda Chromium menahan pesan
  DevTools ke renderer, jadi state dilaporkan `unknown(navigating)`; navigasi
  yang macet berakhir eskalasi, bukan observasi halaman lama. Aksi yang
  tertahan dialog JS ditolak sendiri oleh skrip setelah tenggat jam dinding
  (asumsi: jam dinding tidak melompat mundur). Satu proses Chromium per run
  (~0,53 s start terukur, ratusan MB RAM); di VM 8 GB ini test dijalankan satu
  browser sekaligus.
- Daemon: preset browser menerima port loopback mana pun dari klien (sama
  dengan preset HTTP); lease per origin. Supervisor belum punya otentikasi
  selain uid sama, dan belum menyimpan riwayat keputusan selain log daemon.
- Android: yang terbukti adalah fase A–D di atas pada satu perangkat
  dan satu profil aplikasi contoh, sesi terawasi. BELUM terbukti:
  rutinitas harian (daily) tanpa pengawasan, combat/3D, aplikasi lain
  tanpa profil+atlas sendiri, dan ketahanan berjam-jam. Fast-path habit
  belum aktif. Atlas/skeleton contoh tidak disertakan.
- Belum ada adapter desktop atau adapter game khusus; game hanya lewat
  jalur Android generik + profil. Tidak ada refleks combat/3D.
- Scheduler daemon belum punya prioritas penuh, backpressure, dan
  deadline/cancel tiga tingkat; admission control + antrean berbatas
  masih rencana (lihat ARSITEKTUR.md). Exactly-once efek eksternal
  tidak dijanjikan; restart tidak auto-resume.
- Belum ada registry playbook (versi/izin/riwayat kegagalan).

## Pelajaran Muse Bridge (26 Des 2026)

`bridge_policy.py` + `policy_vectors/bridge_policy.json` membawa
kontrak dari tes perangkat Muse Bridge 0.2.0-0.2.5, dengan titik
penegakan di repository ini: `run_uiautomator_dump` adalah satu-satunya
jalur dump nyata dan selalu melewati `DumpGate`;
`android_live.MappingSession` menyediakannya sebagai
`probe_uiautomator`; `AndroidAdapter.act` memakai gerbang aksi bersama
dan kill switch; dan `daemon.EventLog.append` meredaksi
notifikasi/diagnosis terstruktur di batas tulis. Aplikasi Bridge
Android ada di repository lain, jadi ini kontrak + golden vectors
untuknya, bukan klaim Python di sini menegakkan aplikasi itu.

- Afirmasi adalah jalur default: opsi membawa rencana/batch lokal,
  konteks, risiko, syarat layar, dan expiry. Timeout berarti tidak ada
  aksi; jawaban terlambat/ganda tidak pernah mengeksekusi; hasil executable melewati
  `running -> executed/failed` dan prompt dapat berakhir
  `answered/timed_out` tanpa running (plus
  `answered_late`, `refused_no_effect`, `failed_unknown_effect`,
  `cancelled`) dapat dikirim ke event sink persisten
  (`bridge_policy.event_log_sink` mengadaptasi ledger ke
  `EventLog.append` daemon). Catatan yang tertinggal
  `running` setelah restart pulih sebagai `failed_unknown_effect`.
- Recording berkelanjutan/batch dengan label jujur: Recording, Paused
  by automation, Paused by you, Accessibility restarting, Stopped.
  Prioritas kill switch > restarting > pause user > pause automation;
  sinyal basi/kontradiktif jatuh ke Stopped, tidak pernah Recording.
- `uiautomator dump` adalah intervensi, bukan observasi pasif: hanya
  probe awal native, tidak pernah verifikasi per hop, dan ditolak saat
  recording, sesi accessibility, atau aksi penting berjalan. Satu
  generasi foreground yang dinyatakan pemanggil maksimal satu probe, dengan cooldown dan catatan
  intervensi bertimestamp. Cakupan bukti: satu Redmi 13C/MIUI pada
  26 Des 2026; idle 5 menit tanpa dump tidak ada unbind accessibility,
  sedangkan tiga dump terkontrol masing-masing menyebabkan
  unbind/reconnect sekitar 1,7-2,7 detik.
- Shadow melaporkan `shadow_would_act`/`shadow_no_act`, tidak pernah
  `executed`, dan tidak boleh masuk pembelajaran habit/fast-path.
  Layar salah escalate tanpa tap buta. Aksi bergantung layar butuh
  bukti kuat; Back/Home global hanya bebas syarat bukti layar, bukan
  bebas kill switch.
- Dump notifikasi penuh dilarang tanpa filter/redaksi allowlist.
  Utamakan layout/event/JPEG kecil; screenshot penuh adalah keyframe
  opt-in eksplisit dengan alasan tercatat. Diagnosis memakai skema
  allowlist (generation/cause/gap), tanpa isi layar, token, atau nama
  paket non-allowlist.
