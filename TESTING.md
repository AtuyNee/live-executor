**Bahasa Indonesia** | [English](TESTING.en.md)

# Alur testing live-executor

Dokumen ini adalah protokol tes perangkat nyata agar setiap sesi
menghasilkan data yang bisa dibandingkan, bukan kesan sesaat.

## Tujuan

- Membuktikan mata frame, refleks input, dan verifikasi transisi.
- Mengukur latensi nyata: input, frame, klasifikasi, hop menu.
- Menemukan kegagalan jujur: unknown, popup iklan, redirect,
  loading stuck, decoder, jaringan.
- Memutuskan perubahan berdasarkan angka, bukan benchmark offline saja.

## Prasyarat

- Izin pengguna untuk sesi dan batas aksi yang jelas.
- Klaim resource/registry bila memakai perangkat bersama.
- Port connect Wireless debugging terbaru dari layar perangkat;
  pairing lama dipakai bila masih berlaku, jangan pairing ulang
  tanpa kebutuhan.
- Layar utama; virtual screen hanya bila terbukti bekerja di
  perangkat itu.
- Satu stream/koneksi persisten, circuit breaker aktif, tidak ada
  restart loop atau banjir tunnel.
- Catat versi: aplikasi target, decoder/libavcodec, resolusi,
  fps/bitrate stream, jalur jaringan.
- Verifikasi aplikasi teratas sebelum tap koordinat apa pun.

## Batas aman

- Navigasi menu normal: fast, tanpa verifikasi berlapis.
- Aksi reversible: verifikasi ringan.
- Gated/forbidden: berhenti/eskalasi. Termasuk pull/gacha, beli,
  mata uang premium, refill, upgrade, hapus, login, pembayaran,
  ubah pengaturan akun.
- Tidak ada force-stop rutin; resume dari state saat itu.
- Buta/frame basi/unknown stabil: berhenti input, eskalasi.
- Popup iklan:
  - Rewarded ad yang memang ditunggu: tunggu selesai (durasi habis,
    tombol tutup/X muncul, reward diberikan), lalu Back sampai
    layar fokus utama.
  - Redirect/safelink tanpa reward: langsung Back sampai layar
    fokus utama.
  - Jangan mempercayai teks Close/X di dalam iklan; utamakan Back.
  - Bila Back membuka dialog keluar, pilih Batal.
- Aplikasi cloud game: hemat kuota, keluar bersih, jangan klaim
  stream game bila hanya menu aplikasi cloud atau iklan yang terlihat.

## Urutan tes

1. **Koneksi** — sambungkan ADB, verifikasi device online, model,
   resolusi, aplikasi teratas, RAM tersedia, status jaringan.
2. **Mata frame tanpa input** — stream 60 detik; catat frame,
   fps, pipe_lag p50/p95, frame_age akhir, gap maksimum, restart.
3. **Input** — ack kanal persisten vs spawn, n>=15 masing-masing;
   batch 3 tap vs serial; catat p50/p95/min dan efek tidak diketahui.
4. **Probe struktur** — aplikasi native: dump UIAutomator, waktu
   dump, node, elemen safe/reversible/gated, label anak terbaca.
   Game/canvas: pastikan terdeteksi canvas_only.
5. **Micro-plan menu aman** — 3 langkah yang expect-nya nyambung;
   ukur tap, hop terdeteksi frame, verdict verified /
   changed_unverified / diverged / wait_loading.
6. **Tur menu** — menu aman kembali ke main; catat hop tiap menu,
   unknown dekat template, popup dan cara dismiss.
7. **Streaming cloud game** — masuk layanan, Play game, loading,
   layar judul, popup dalam game, menu dalam game. Ukur tier
   menu_idle vs transition. Bedakan frame game dari iklan/menu cloud.
8. **Pemulihan** — unknown, loading lama, iklan rewarded, redirect,
   dialog keluar, frame berhenti. Pastikan berhenti/Back yang benar.
9. **Cleanup** — kembali Home/main, keluar sesi cloud, disconnect
   bersih, matikan forwarder, lepas klaim, kirim log.

## Metrik wajib

- Waktu observasi dan port/jalur koneksi (tanpa secret).
- fps efektif, pipe_lag p50/p95, frame_age, gap frame maksimum.
- Ack input p50/p95/min, batch vs serial.
- Waktu dump UIAutomator, node, safe/reversible/gated.
- Hop menu: tap ms, deteksi frame ms, verdict.
- RAM tersedia awal/akhir, tanda aplikasi/jaringan dibunuh sistem.
- Restart, reconnect, unknown, diverged, loading_stuck.
- Tahap tercapai secara persis; kegagalan disebut apa adanya.

## Kriteria lulus/gagal

Lulus bila:

- Mata frame segar, pipe_lag p95 < 500 ms, 0 restart loop.
- Navigasi menu aman selesai tanpa tap tebakan.
- Gated/popup iklan tidak diklik otomatis.
- Data angka cukup untuk membandingkan sebelum/sesudah.

Gagal/berhenti bila:

- Buta > 2 detik atau frame basi dipakai untuk aksi.
- Aplikasi teratas tidak sesuai target tap.
- Iklan/redirect membuka aplikasi lain dan Back tidak memulihkan.
- Unknown stabil, loading stuck, atau verdict diverged.
- Decoder/library tidak cocok; jangan ganti fallback lambat lalu
  mengklaimnya setara.

## Data yang dicatat

- Ringkasan angka dan verdict, bukan screenshot pribadi.
- Frame bukti hanya bila tidak memuat isi pribadi; hapus yang memuat
  chat/notifikasi.
- Keputusan: lanjut, perbaiki offline, atau tes ulang.
- Batas jujur: apa yang belum terbukti.

## Tes berikutnya: stream Endfield

1. Verifikasi aplikasi teratas = CloudMoon sebelum tap Play.
2. Tap ikon Endfield satu kali; bila iklan/redirect muncul, ikuti
   aturan rewarded vs redirect di atas, jangan tap Close iklan.
3. Tunggu loading/connecting tanpa input tebakan.
4. Catat layar judul, server, popup dalam game, menu utama.
5. Ukur fps/pipe_lag/frame_age per tahap dan hop menu aman.
6. Keluar bersih sebelum kuota habis; laporkan tahap tercapai.

## Pemeriksaan policy Bridge (26 Des 2026)

- Gate dump: tolak dump per hop, saat recording, sesi accessibility,
  dan aksi penting; tolak dump kedua dalam satu generasi foreground
  dan di dalam cooldown; catat tiap intervensi dengan timestamp;
  klasifikasikan unbind idle terpisah dari churn sesudah dump. Ukur
  stabilitas idle tanpa dump sebelum menyimpulkan churn.
- Afirmasi: UUID tidak bergantung proses; tes lokal memeriksa
  keunikan 1.000 pembuatan; timeout serta jawaban terlambat
  atau ganda memanggil executor nol kali; syarat layar dicek ulang
  saat eksekusi; kill switch membatalkan opsi pending; catatan
  `running` setelah restart menjadi `failed_unknown_effect`.
- Label recording: uji tabel prioritas lengkap; sinyal basi atau
  kontradiktif tidak pernah menampilkan Recording.
- Shadow/run: shadow tidak pernah melaporkan `executed` dan tidak
  menulis bukti habit; run layar salah escalate dengan nol tap.
- Data: body/title/text notifikasi dan paket non-allowlist tidak
  pernah sampai event log; key diagnosis tidak dikenal ditolak di
  batas tulis; screenshot penuh wajib opt-in keyframe eksplisit.
