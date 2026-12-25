**Bahasa Indonesia** | [English](FLOW.md)

# Alur perantara, dijelaskan sederhana

Perantara bukan Muse yang mengetuk layar manual sambil berpikir lama.
Perantara adalah program lokal yang menjadi **mata dan refleks**;
Muse adalah **supervisor** yang menentukan tujuan, batas, dan
menangani pengecualian.

## Satu putaran alur

```
mata frame segar
  -> kenali state layar (main? popup? connecting? unknown?)
  -> cari persegi aman di skeleton (elemen interaktif, bukan dekorasi)
  -> aksi lokal (tap persegi itu)
  -> verifikasi transisi (layar berubah seperti diharapkan?)
  -> lanjut putaran berikutnya
unknown / gated / buta -> berhenti input, eskalasi ke Muse
```

- **Mata**: satu stream persisten memberi frame terbaru. Frame lama
  dibuang, tidak diantre. Kalau frame berhenti (buta), tidak ada aksi.
- **Kenali state**: fingerprint/template persegi jangkar, bukan OCR
  tiap frame dan bukan memahami seluruh gambar.
- **Persegi aman**: tiap elemen interaktif adalah persegi berisi
  fungsi, koordinat, risiko, dan layar tujuan. Elemen dekoratif/
  animasi tidak masuk daftar. Risiko gated/forbidden (pull, beli,
  login, refill, upgrade) tidak pernah diketuk otomatis.
- **Aksi lokal**: program mengetuk sendiri dalam milidetik, tanpa
  menunggu Muse berpikir. Inilah bypass kelemahan refleks Muse.
- **Verifikasi**: sesudah aksi, layar harus berubah ke state yang
  diharapkan. Kalau tidak, berhenti dan eskalasi, bukan menebak lagi.
- **Eskalasi**: unknown stabil, gated, buta, atau timeout diteruskan
  ke Muse lewat kanal attention. Muse memutuskan atau bertanya ke
  pengguna. Tidak ada resolve/retry otomatis.

## Aturan masuk sesi (perbaikan insiden 20 Des 2026)

Insiden fase B: skrip menjalankan force-stop + launch di setiap run,
sehingga game yang sedang loading ditutup berulang kali. Aturan baru
(`android_flow.py`, dites offline):

1. **Tidak ada force-stop di alur rutin.** Sama sekali.
2. **Resume dari state saat itu.** Game yang sudah berjalan
   (loading, START ready, connecting, popup, menu) dilanjutkan.
3. **Launch hanya bila game terbukti belum berjalan**, satu kali.
4. **`ak_connecting` adalah state tunggu sah.** Ditunggu sabar
   (timeout 600 detik, event berkala tiap 15 detik) tanpa input dan
   tanpa restart. Layar hitam loading diperlakukan sama.
5. **Unknown stabil = eskalasi dan berhenti.** Bukan run ulang.
6. **Satu sesi stream persisten** melintasi START -> connecting ->
   main -> menu. Tidak ada run terpisah yang mengulang launch.

## Siapa melakukan apa

| Peran | Tugas |
|---|---|
| Perantara (daemon/navigator) | mata, refleks, verifikasi, tunggu sabar |
| Muse | tujuan, batas, peta skeleton, keputusan pengecualian |
| pengguna | izin sesi, keputusan sensitif (login/beli/pull) |
| Alat bantu kode/review | bantu kode/review offline bila diminta, tidak mengendalikan perangkat |

## Global vs profil aplikasi

Alur di atas adalah inti global. Nama state, paket, koordinat persegi,
popup, tur menu, dan aksi terlarang adalah data profil aplikasi
(mis. `profiles/ak_bilibili.py` + atlas/skeleton-nya), bukan logika kaku
di kernel. Aplikasi lain memakai alur yang sama dengan profilnya sendiri.

## Tier risiko (22 Des 2026, prinsip pengguna)

Navigasi normal memang dibuat developer untuk diklik, di game maupun
aplikasi biasa. Verifikasi proporsional akibatnya:

- **fast** — elemen `safe` navigate/dismiss/view_only: tap langsung,
  verifikasi transisi yang cocok tidak menghabiskan langkah terpisah.
- **light** — `reversible`: tap lalu verifikasi transisi seperti biasa.
- **escalate** — `gated`/`forbidden` dan popup iklan (`info.ad`):
  tidak pernah diklik otomatis, apa pun labelnya.
- **unknown terstruktur** — layar belum dikenal tetapi probe
  UIAutomator (`uiautomator_probe.py`) memberi kandidat navigasi
  `safe`: satu langkah aman dicoba, tidak diulang, gated/iklan tidak
  dipilih. Game canvas terdeteksi `canvas_only`, tanpa kandidat.

## Kanal input persisten + micro-playbook (22 Des 2026)

- **Kanal input persisten** (`input_channel.py`): satu proses
  `adb shell` jangka panjang, perintah `input ...` lewat stdin,
  penanda selesai unik per aksi. Fallback runner sekali-jalan hanya
  bila kanal mati sebelum perintah terkirim. Ack timeout = efek
  tidak diketahui: tidak ada retry/fallback aksi yang sama.
  Circuit breaker mencegah banjir proses/tunnel. Benchmark lokal
  (`bench_input_channel.py`, /bin/sh pengganti adb shell, n=200):
  persisten p50 0,038 ms vs spawn/aksi p50 0,991 ms overhead lokal.
  Itu bukan latensi perangkat/jaringan.
- **Micro-playbook** (`micro_playbook.py`): supervisor memberi
  rencana 1-5 langkah (target 3-5) sekali; divalidasi terhadap
  skeleton sebelum jalan (elemen gated/forbidden/popup iklan
  menolak seluruh rencana), dijalankan lokal oleh Navigator, dan
  berhenti mengeskalasi bila layar dikenal menyimpang dari prediksi
  (`micro_diverged`, tanpa tap tambahan).

## Data real perangkat (22 Des 2026)

- Probe UIAutomator Settings: label anak digabungkan ke parent
  clickable; hasil 17 safe, 2 reversible, 0 gated. Dump XML
  3,9-4,1 detik, terlalu lambat untuk verifikasi tiap hop.
- Kanal input persisten ack bersih lewat jaringan, tetapi tidak
  lebih cepat di perangkat nyata: p50 525,1 ms vs spawn 495,7 ms.
  Biaya dominan perintah input di device + jaringan.
- Batch 3 tap dalam satu shell menang jelas: 473-535 ms vs serial
  1.079-1.712 ms.
- Decoder scrcpy menerima pasangan libavcodec/libavutil terverifikasi
  62/60 dan 63/61; versi lain ditolak fail-loud.
- Micro-plan menu dengan frame: hop berubah 591-1.625 ms, verdict
  `changed_unverified` karena belum ada template layar tujuan.
- Stream cloud game Endfield via CloudMoon belum tercapai pada tes
  ini: iklan Gemini/redirect terbuka dan teks Close justru membuka
  aplikasi lain. Angka frame iklan bukan bukti stream game.
- Pelajaran iklan: rewarded ad ditunggu selesai (durasi habis,
  tombol tutup/X muncul, reward diberikan) lalu Back; redirect
  tanpa reward langsung Back sampai layar fokus utama. Jangan
  mempercayai teks Close/X di dalam iklan.

## Alur afirmasi-dulu (26 Des 2026)

Siapkan opsi sebelum bertanya: tiap opsi sudah membawa rencana/batch
lokal, konteks, risiko, syarat layar, dan expiry. Satu ketukan
menjalankan rencana lokal itu tanpa putaran model lagi; timeout atau
prompt diabaikan berarti tidak ada aksi. Cek ulang syarat layar saat
eksekusi, catat `running` dan hasil terminal, dan tampilkan hasil
sebelum prompt hilang. Kumpulkan data layar berkelanjutan dalam batch
dengan label pause/gap jujur, bukan kembali ke dashboard untuk tiap
capture. Perlakukan dump hierarki sebagai intervensi yang dapat
meng-churn accessibility service: hanya probe awal native, tidak pernah
verifikasi per hop, tidak pernah saat recording atau beraksi.
