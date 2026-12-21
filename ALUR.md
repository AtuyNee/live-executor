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
