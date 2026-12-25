**Bahasa Indonesia** | [English](ARCHITECTURE.md)

# Perantara live global untuk Muse

## Tujuan

Mengurangi delay antar-aksi Muse pada pekerjaan interaktif yang state-nya
berubah terus: game, browser, desktop, aplikasi Android, panel web, dan
proses lain yang membutuhkan observasi serta aksi berurutan.

Perantara bukan AI pihak ketiga dan bukan pengganti Muse. Ia adalah
program lokal yang berjalan terus, memegang state terbaru, menjalankan
langkah deterministik, dan mengeskalasi keadaan baru kepada Muse.

## Pembagian peran

- **pengguna**: menentukan tujuan, batas, dan keputusan penting.
- **Muse**: supervisor. Memahami konteks, memilih strategi, membuat atau
  memperbarui playbook, menangani pengecualian, dan melaporkan hasil.
- **Perantara lokal**: operator/refleks. Mengamati state, menunggu kondisi,
  menjalankan aksi yang sudah disetujui, memverifikasi transisi, dan
  berhenti saat state tidak dikenal.

## Komponen

### 1. Adapter lingkungan

Setiap lingkungan menyediakan observasi dan aksi melalui antarmuka yang
sama:

- Android: ADB + scrcpy, UIAutomator, input tap/swipe/key.
- Browser: DOM, accessibility tree, screenshot, klik/ketik/navigasi.
- Desktop: screenshot/stream, keyboard/mouse, accessibility API.
- API/CLI: status terstruktur dan perintah langsung.
- Game stream: frame video, template/OCR, keyboard/mouse/gamepad virtual.

Adapter tidak mengambil keputusan tingkat tinggi. Ia hanya melaporkan
state dan mengeksekusi aksi atomik.

### 2. State store live

Perantara menyimpan:

- observasi terbaru beserta timestamp;
- frame/DOM/status terakhir yang valid;
- state semantik saat ini dan tingkat keyakinannya;
- aksi terakhir, waktu, dan hasil verifikasinya;
- riwayat transisi singkat;
- status stale, loading, error, atau terputus.

Muse membaca ringkasan state ini, bukan menunggu screenshot mentah untuk
setiap langkah kecil.

### 3. Perception lokal

Lapisan cepat untuk mengenali keadaan yang sudah diketahui:

- hash/diff frame untuk mendeteksi perubahan;
- template matching dan warna untuk tombol/ikon;
- OCR untuk teks penting;
- DOM/accessibility tree bila tersedia;
- detektor loading, popup, error, dan layar selesai;
- model visi kecil lokal hanya bila aturan deterministik tidak cukup.

Hasilnya berupa state semantik, misalnya `app_home`,
`app_title`, `login_required`, atau `unknown_popup`.

### 4. Playbook/state machine

Playbook adalah aturan terstruktur, bukan prompt bebas:

```yaml
state: app_title
when:
  template: ketuk_untuk_melanjutkan
  confidence: ">= 0.90"
actions:
  - tap_center
expect:
  any_state: [loading, in_game_popup, main_menu]
timeout_seconds: 45
on_unknown: escalate_to_claude
```

Setiap transisi wajib mempunyai:

- prasyarat state;
- aksi yang diizinkan;
- state hasil yang diharapkan;
- timeout;
- batas retry;
- kondisi berhenti/eskalasi.

### 5. Executor dan watchdog

Executor menjalankan loop observasi-aksi-verifikasi tanpa menunggu Muse
untuk langkah yang sudah dikenal. Watchdog menghentikan loop bila:

- observasi basi melewati batas waktu;
- state tidak berubah setelah aksi;
- state baru tidak dikenal;
- muncul login, pembayaran, CAPTCHA, atau pilihan penting;
- koneksi terputus;
- retry melewati batas;
- aksi berikutnya berada di luar izin/playbook.

### 6. Kanal eskalasi ke Muse

Saat berhenti, perantara mengirim paket konteks ringkas:

- tujuan dan playbook yang sedang berjalan;
- state terakhir dan timestamp;
- observasi/frame terbaru;
- aksi terakhir dan hasilnya;
- pilihan aksi yang tersedia;
- alasan eskalasi.

Muse memutuskan langkah berikutnya, lalu dapat memperbarui playbook agar
keadaan yang sama berikutnya ditangani lokal.

## Bentuk program

Bentuk awal yang realistis adalah daemon lokal, misalnya Python atau Rust,
dengan:

- proses persisten;
- API lokal HTTP/WebSocket atau Unix socket;
- adapter per lingkungan;
- file playbook YAML/JSON;
- log transisi dan screenshot kegagalan;
- CLI untuk start, stop, status, dan menjalankan playbook.

AI pihak ketiga tidak wajib. Model kecil lokal dapat ditambahkan sebagai
perception tambahan, tetapi inti perantara adalah program deterministik.

## Tahapan pembangunan

1. **Kernel minimal**: daemon, state store, event log, API status/aksi,
   watchdog, dan satu adapter.
2. **Adapter Android/scrcpy**: latest-frame, tap/swipe/key, template/OCR,
   playbook aplikasi contoh untuk pengujian.
3. **Adapter browser**: DOM/accessibility state dan aksi web berurutan.
4. **Adapter desktop/API**: state dan aksi dari aplikasi lain.
5. **Playbook registry**: versi, izin, batas retry, dan riwayat kegagalan.
6. **Supervisor loop**: Muse membaca event/eskalasi dan memperbarui
   playbook tanpa berada di setiap langkah kecil.

## Batas yang tidak hilang

- Perantara tidak memberi Muse refleks manusia atau pemahaman game
  real-time secara ajaib.
- Combat kompleks, navigasi 3D, dan state yang belum dipetakan tetap
  membutuhkan pengamatan dan keputusan Muse atau playbook khusus.
- Playbook yang salah dapat mengulang kesalahan lebih cepat; karena itu
  verifikasi state, timeout, retry terbatas, dan eskalasi wajib ada.
- Aksi sensitif tetap membutuhkan izin pengguna sesuai batas tugas.

## Kesimpulan

Ini layak dibangun bertahap sebagai infrastruktur global Muse, bukan
script sekali pakai untuk satu game. Nilai terbesarnya muncul pada tugas
berulang dan interaktif: Muse menentukan arah, perantara menjaga ritme
live, dan pengguna hanya dilibatkan pada keputusan yang benar-benar penting.

---

## Keadaan implementasi (19 Des 2026, tahap 3)

Bagian di atas adalah visi. Bagian ini mencatat apa yang SUDAH dibangun
dan keputusan yang diambil, dengan bukti di test/benchmark.

### Lapisan yang ada

```
Muse / pengguna ── cli.py ──┐
                          │  HTTP/JSON di atas Unix socket (0600, SO_PEERCRED uid sama)
                    daemon.py ── events.jsonl (append-only, seq global) + ring buffer
                          │      lease per target (memori + flock), registry adapter tetap
                    kernel.Executor (satu per run, thread sendiri, on_event -> log live)
                          │
        ┌─────────────────┼──────────────────┐
  SimulatedAdapter   HttpJsonAdapter     CliJsonAdapter        perception.py
  (adapters.py)      (http_adapter.py)   (cli_adapter.py)      (belum tersambung)
                     fixture_server.py   fixture_cli.py
```

### Keputusan tahap 3 dan alasannya

1. **Unix socket, bukan TCP.** Tidak ada port yang bisa dijangkau proses
   lain lewat jaringan; izin file (0600, direktori induk wajib milik uid
   ini dan tidak bisa ditulis orang lain) + SO_PEERCRED menjadi kontrol
   akses. chmod dilakukan sebelum `listen()`, jadi tidak ada jendela di
   mana socket bisa di-connect dengan izin longgar.
2. **Klien tidak pernah mengirim argv, URL bebas, atau payload aksi.**
   `POST /runs` hanya memilih dari registry adapter tetap (`sim`, `http`
   dengan preset aksi, `cli` dengan profil). Playbook wajib berada di
   playbook-root dan di-hash dari byte yang sama dengan yang di-parse.
   Menambah adapter nyata = perubahan kode yang di-review, bukan konfigurasi
   runtime.
3. **Log event = sumber kebenaran.** Setiap event membawa seq global,
   run_id, dan sha256 playbook; event status (run_started/finished,
   escalation_opened/resolved, run_aborted) membawa rekaman lengkap
   sehingga restart cukup memutar ulang log. Ring buffer hanya untuk
   long-poll cepat; klien yang tertinggal mendapat `truncated: true`.
4. **Restart tidak pernah melanjutkan run.** Run yang tercatat `running`
   ditandai `aborted/daemon_restart` dan dibuka eskalasi. Alasan: daemon
   tidak tahu apakah aksi terakhir sudah diterapkan; melanjutkan berarti
   menebak.
5. **Eskalasi menahan target.** Lease berpindah dari run ke eskalasi tanpa
   jeda; run baru pada target itu ditolak 409 sampai supervisor me-resolve.
   Ini mencegah loop supervisor yang "coba lagi" otomatis atas state
   sensitif/tak dikenal. Resolve tidak melanjutkan apa pun (kernel tidak
   punya resume); `abort=true` menandai run `aborted`, `abort=false`
   mencatat "ditangani". Keduanya melepas target.
6. **Satu run aktif per target** ditegakkan dua lapis: tabel di memori
   (cepat, pesan jelas) dan `flock` per target di lease-dir (melindungi
   dari daemon kedua yang berbagi lease-dir). Satu daemon per state-dir
   juga dikunci flock.
7. **Hook event kernel (`on_event`) sinkron di thread run.** Event sampai
   ke log dan klien long-poll SEBELUM kernel mengambil langkah berikutnya.
   Biayanya satu append log per event (diukur di BENCHMARK.md); exception
   di pengamat ditelan agar tidak mengubah jalannya run.
8. **Adapter CLI:** argv tetap tanpa shell, argv[0] absolut, env minimal
   (env daemon tidak diwariskan), timeout membunuh seluruh grup proses
   (termasuk cucu yang memegang pipa), batas output, stderr tidak pernah
   masuk paket eskalasi. `captured_at` = saat spawn status (batas bawah
   konservatif), `sent_at` = saat proses aksi keluar.

### Bukti

- `test_daemon.py` (38): izin socket, daemon ganda, socket basi, validasi
  request, long-poll, kursor tanpa lompatan, ring terpotong, JSONL seq
  lengkap, lease memori + flock antar-daemon, target ditahan eskalasi,
  stop, shutdown, resolve, restart setelah SIGKILL (aborted, eskalasi,
  target ditahan, tidak ada event kernel baru, log append-only dengan
  baris terpotong), adapter HTTP/CLI nyata lewat daemon, cli.py subprocess.
- `test_cli_adapter.py` (30): kontrak, allowlist tanpa spawn, prasyarat,
  hang dibunuh, cucu dibunuh, output banjir, env tidak bocor, close.
- `test_fuzz.py`: 5000 kasus acak per `python3 -m unittest` (60.000 kasus
  dengan 3 seed saat pengembangan) tanpa pelanggaran invarian I1–I10;
  mutan kernel (abaikan confidence / abaikan basi) tertangkap.
- `bench.py` -> `BENCHMARK.md`.

### Batas jujur tahap 3

- Log tidak dirotasi; restart membaca seluruh log (O(ukuran log)).
  Default hanya write tanpa fsync: tahan crash proses, belum tentu tahan
  mati listrik (`--fsync` tersedia).
- Kontrol akses hanya "uid sama". Proses apa pun milik uid ini bisa
  memulai/menghentikan run; tidak ada token/peran per endpoint.
- Identitas target berbasis string: `http:localhost:P` dan
  `http:127.0.0.1:P` dianggap target berbeda.
- Preset HTTP bisa diarahkan ke port loopback mana pun milik siapa pun di
  mesin ini (payload tetap bentuk fixture). Untuk adapter nyata, base_url
  sebaiknya juga ikut registry, bukan dari klien.
- Run yang adapternya macet melebihi batas join saat shutdown (5 s) bisa
  hidup lebih lama dari log; event-nya dibuang dan dihitung.
- Fuzz memakai lingkungan sintetis dan FakeClock; jalur macet/hang
  diuji terpisah dengan waktu nyata, bukan di fuzz.
- Perception belum tersambung ke adapter; belum ada adapter Android,
  browser, desktop, atau game. Tidak ada refleks combat/3D.

---

## Keadaan implementasi (19 Des 2026, tahap 4)

### Lapisan yang ada

```
Muse ── supervisor.py (follow long-poll, paket eskalasi, keputusan eksplisit)
  │        └── cli.py (klien Unix socket)
daemon.py ── registry adapter tetap: sim | http fixture_job | cli fixture_job | browser fixture_web
  │
kernel.Executor
  │
BrowserAdapter (browser_adapter.py) ── cdp.py (pipa DevTools socketpair + CDP sinkron, tanpa port TCP)
  │        └── ChromiumProcess: Chromium headless lokal, profil sementara, grup proses
fixture_web.py (loopback, 24 varian fault)
```

### Keputusan tahap 4 dan alasannya

1. **Klasifikasi + cek + aksi dalam SATU task JS.** click/type dikirim
   sebagai satu `Runtime.evaluate` yang mengklasifikasi ulang halaman,
   memeriksa state == `Action.rule_state`, elemen tepat satu/terlihat/
   enabled/tidak tertutup/di dalam dialog bila ada dialog, lalu bertindak.
   JS halaman bersifat single-thread, jadi tidak ada jendela di mana layout
   atau skrip halaman bisa menyela antara cek dan aksi. Ini menutup race
   observe→act di sisi browser (padanan `if_state` adapter HTTP). Harganya:
   event DOM `isTrusted=false`. `Input.dispatchMouseEvent` (event tepercaya)
   sengaja tidak dipakai karena koordinat dihitung di satu panggilan dan
   diklik di panggilan lain — popup yang muncul di antaranya akan menerima
   klik buta.
2. **Isolated world.** Snapshot dan aksi berjalan di dunia JS terpisah
   (`Page.createIsolatedWorld`), sehingga skrip halaman tidak bisa menimpa
   `querySelectorAll`, setter `value`, dsb. DOM tetap milik halaman, jadi
   halaman tetap bisa memalsukan isinya sendiri — itulah sebabnya hanya
   fixture loopback yang dipercaya.
3. **Dialog JS menahan renderer.** Selama `alert()` terbuka, evaluate
   tertahan. Adapter menunggu balasan sambil memantau event
   `Page.javascriptDialogOpening` (berhenti menunggu = state `js_dialog`),
   dan setiap aksi membawa tenggat jam dinding sehingga skrip aksi yang baru
   sempat jalan setelah dialog ditutup belakangan menolak dirinya sendiri.
   Dialog yang muncul saat menunggu balasan aksi = `ok=False` "efek tidak
   diketahui" (konservatif).
4. **Navigasi tertunda dilacak dari event, bukan ditanya.** Diukur:
   `Page.getFrameTree` lalu `Runtime.evaluate` tertahan selama navigasi
   lintas-dokumen belum commit (Chromium menyuspensi pesan DevTools ke
   renderer). Main frame dan loaderId dilacak dari `Page.frameNavigated`;
   navigasi tertunda dilaporkan `unknown(navigating)` seketika (tanpa
   membuang timeout) dan aksi ditolak. Pengaman: setelah 2 s snapshot dicoba
   lagi agar flag tidak macet bila event penutup tidak datang.
5. **Deteksi sensitif bawaan tidak bisa ditimpa konfigurasi.** Urutan:
   dialog JS → about:blank → origin/halaman error → captcha → pembayaran →
   login → frame buram (`opaque_frame`) → state_rules. Sinyal dicari di
   dokumen, open shadow root, dan iframe same-origin yang terlihat; frame
   terlihat yang isinya tidak bisa dibaca = unknown (tidak bisa dibuktikan
   aman = tidak aman). Kernel juga menganggap `captcha_required` sensitif
   bawaan. Adapter menolak aksi DOM apa pun saat halaman sensitif (lapis
   kedua di bawah kernel).
6. **Ambigu = unknown.** Dua state_rule berbeda cocok, rule overlay ganda,
   selector rule invalid, atau tidak ada yang cocok → `unknown` confidence 0.
   Dialog DOM terlihat yang tidak dikenali rule overlay → `dialog_open`
   (playbook boleh menanganinya, tetapi aksi tetap wajib menunjuk elemen di
   dalam dialog).
7. **Konfigurasi browser = kode.** `state_rules`, aksi, dan allowlist origin
   profil `fixture_web` ada di registry kode (`daemon.BROWSER_PROFILES`).
   Klien daemon hanya memilih profil + base_url (IP loopback literal, port
   eksplisit, path sesuai profil). Chromium baru dijalankan di thread run
   setelah lease didapat, sehingga permintaan yang ditolak tidak pernah
   memunculkan proses.
8. **Kebutuhan khusus VM/build ini diukur, bukan ditebak.** Root → Chromium
   dijalankan sebagai uid khusus 61001 DENGAN sandbox (diukur: renderer di pid
   namespace bersarang + filter seccomp-bpf tambahan; root+`--no-sandbox` tidak
   punya keduanya); `nobody` ditolak karena di sebagian lingkungan
   memiliki biner Chromium.
   Build Muse Browser → wajib kebijakan WebGL (diberi daftar
   kosong) dan menerapkan Local Network Access pada navigasi top-level;
   `--disable-features=LocalNetworkAccess*` tidak berpengaruh, transisi
   `typed` tidak berpengaruh, sedangkan `--ip-address-space-overrides`
   per host:port origin allowlist berhasil dan paling sempit. Rincian flag:
   README.
9. **DevTools lewat pipa, bukan port.** `--remote-debugging-pipe` dengan
   socketpair Unix: tidak ada port TCP yang bisa dijangkau proses lain atau
   halaman, dan Chromium keluar sendiri (~0,1 s diukur) saat induk mati karena
   membaca EOF. Profil yatim (direktori) disapu daemon saat start berdasarkan
   `owner.json` (pid + starttime). Shutdown daemon menutup adapter yang thread
   run-nya belum selesai (mis. masih start).
10. **Supervisor tanpa otomatisasi keputusan.** `supervisor.py` hanya
   membaca, meringkas, dan menyalurkan keputusan eksplisit yang menyebut id
   eskalasi persis (plus `--expect-code` opsional). Tidak ada retry, tidak
   ada run baru otomatis. Paket eskalasi stabil (kode, sensitif, state,
   observasi tersaring, transisi, aksi terakhir, template keputusan).

### Bukti

- `test_cdp.py` (11, tanpa Chromium): framing NUL, tenggat, ukuran, balasan
  basi, event sesi asing, interupsi, close lintas thread.
- `test_browser_adapter.py` (40, Chromium nyata): alur goal, popup DOM,
  dialog JS, login/pembayaran/CAPTCHA tanpa aksi, elemen hilang/ambigu/
  tertutup, state ambigu, race observe→act, popup sebelum act, dialog JS
  memblokir klik, hang navigasi, renderer macet, navigasi gagal, origin luar,
  allowlist aksi tanpa CDP, allowlist navigasi saat konstruksi, field
  sensitif, facts tanpa nilai input, kontrak seq/captured_at/sent_at,
  browser dibunuh, renderer crash, close idempoten lintas thread, start gagal;
  tambahan review: login di iframe/shadow/password kustom, iframe buram,
  contenteditable tidak bocor, tanpa port TCP, uid khusus + sandbox, LNA ke
  port loopback lain (kanari), unduhan ditolak (dengan kontrol positif),
  induk SIGKILL → Chromium keluar + profil disapu.
  Setiap test memastikan proses dan profil sementara hilang.
- `test_daemon.TestBrowserDaemon` (3) + SIGKILL daemon saat run browser +
  shutdown menutup adapter yang masih start; `test_supervisor.py` (19).
- `bench_browser.py` (angka di README).

### Batas jujur tahap 4

- Terbukti hanya: Chromium headless lokal + fixture loopback sintetis.
  Belum situs nyata, login/akun, Android, desktop, atau game.
- Sandbox + uid 61001 terverifikasi hanya di lingkungan pengembangan; semua adapter berbagi
  uid itu, proses browser (bukan renderer) tidak ter-sandbox, dan pelolos
  sandbox bisa meninggalkan proses yang tidak menyebut direktori profil.
- Event DOM tidak tepercaya; window.open/tab baru dan closed shadow root
  belum ditangani; iframe lintas origin selalu `unknown` (ketat).
- `allow_remote` belum berguna (proxy blackhole memblokir semua trafik luar).
- Navigasi tidak atomik dengan cek prasyaratnya; aksi yang tertahan dialog
  bergantung pada jam dinding yang tidak melompat mundur.

---

## Arsitektur global multi-process/event-driven (20 Des 2026)

Usulan pengguna: perantara global, bukan Android saja; ganti
turn-based chase menjadi proses berjalan bersamaan.

- Muse satu instans tetap turn-based. Yang paralel: subagent/background
  tugas independen, daemon (thread per run, target berbeda), adapter proses
  OS. Loop observasi-aksi-verifikasi ditutup di daemon; Muse bangun hanya
  untuk keputusan.
- Antarmuka supervisor: ringkasan keadaan + interupsi prioritas, bukan
  aliran event per langkah. Diimplementasikan `GET /attention` +
  `Supervisor.attention()`: level-triggered, eskalasi terbuka terurut
  prioritas (sensitif/wedged/daemon > deadline/act gagal > unknown) lalu
  usia, ringkasan run aktif/lease, long-poll. Tidak ada resolve otomatis.
- Jalur event kernel tidak lagi append log di dalam lock daemon (L1
  sebagian); append status run_finished/resolve/start masih di dalam lock
  demi urutan state/lease.
- Berikutnya: admission control + token resource + antrean berbatas 429,
  deadline/cancel tiga tingkat, idempotent per aksi, snapshot+rotasi,
  metrics/health. Preemption otomatis dan worker per proses ditunda sampai
  ada bukti kebutuhan. Exactly-once efek eksternal tidak dijanjikan;
  restart tidak auto-resume.

---

## Keadaan implementasi (20 Des 2026, Android fase A–D)

Adapter Android terbukti di perangkat nyata dalam sesi terawasi:
pipa frame persisten scrcpy-server + decoder libavcodec per paket
(fase A), refleks START + settle popup berbatas dismiss maks 3
(fase B), tur menu aman terverifikasi transisi (fase C), dan rute
main → mail → back tercatat sebagai habit (fase D). Inti global
(`android_flow.py`, `navigator.py`, `skeleton.py`, `habit.py`,
`perception.py`, `scrcpy_stream.py`) terpisah dari profil aplikasi
(`profiles/`, contoh Arknights Bilibili; atlas/skeleton hasil
pemetaan perangkat tertentu tidak disertakan).

Batas jujur: belum rutinitas harian tanpa pengawasan, belum
combat/3D, belum adapter desktop/game khusus, fast-path habit belum
aktif, dan scheduler prioritas/backpressure/deadline penuh belum ada.
Detail dan angka: README.md.

## Kontrak policy Bridge (26 Des 2026)

`bridge_policy.py` adalah kontrak bersama dari tes perangkat Muse
Bridge, dan `policy_vectors/bridge_policy.json` adalah golden vectors
yang dapat dijalankan implementasi lain apa adanya. Penegakan di repo
ini sengaja di titik panggil nyata, bukan hanya dokumentasi: gate dump
di `uiautomator_probe.run_uiautomator_dump` (dipakai
`android_live.MappingSession.probe_uiautomator`), gerbang aksi dan kill
switch di `AndroidAdapter.act`, serta redaksi notifikasi/diagnosis di
`daemon.EventLog.append`. Hasil afirmasi dapat dikirim ke event sink;
`bridge_policy.event_log_sink` mengadaptasinya ke `EventLog` daemon,
sink persisten yang dimaksud, bukan jalur
pemulihan JSONL kedua. Shadow adalah evaluasi di luar jalur transisi
terverifikasi executor dan tidak boleh menulis bukti habit/fast-path.
