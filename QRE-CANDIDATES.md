# Kandidat qre: visual grounding & UIAutomator (22 Des 2026)

Pencarian `qre` 6 sudut (GUI grounding, UIAutomator, accessibility,
MaaFramework, UI-TARS, OS-Atlas): 62 kandidat unik, 1,7 dtk.

| Kandidat | Lisensi | Aktivitas | Nilai untuk live-executor |
|---|---|---|---|
| MaaXYZ/MaaFramework ★5410 | LGPL-3.0 | push 3 hari lalu | Mesin pipeline visual/OCR/template matang + binding Python (MaaFw). Terbaik sebagai referensi/interop profil game; bukan pemahaman umum. LGPL perlu diperhatikan bila dibundel. |
| KnifeLemon/Droidline ★591 | MIT | push 48 hari lalu | Automasi Android dari Python/HTTP/MCP tanpa ADB, app di HP + accessibility. Menarik untuk aplikasi native; butuh app/izin baru di HP, belum diuji. |
| Krosxx/Android-Auto-Api ★655 | Apache-2.0 | push 63 hari lalu | Library Kotlin accessibility di dalam app Android. Berguna bila membuat companion app sendiri; tidak langsung dari Python. |
| bytedance/UI-TARS ★11718 | Apache-2.0 | arsip, push 328 hari lalu | Model GUI agent 7B; pemahaman layar baru kuat, tetapi butuh GPU/inferensi besar. Penasihat offline saja, tidak dipasang. |
| OS-Copilot/OS-Atlas ★463 | Apache-2.0 | push 610 hari lalu | Model grounding 4B/7B, data besar; tua dan berat (transformers+GPU). Tidak dipasang. |
| groundingpi/GroundingPI ★426 | Apache-2.0 | push 51 hari lalu | Model grounding 4B aktif; tetap kelas GPU/vLLM. Kandidat penasihat masa depan, bukan refleks. |
| appium/appium-uiautomator2-server ★415 | Apache-2.0 | push hari ini | Server UIAutomator2 matang; berat untuk kebutuhan probe XML sederhana. |

Keputusan: yang diterapkan sekarang adalah probe UIAutomator XML
offline (`uiautomator_probe.py`, stdlib saja) — tanpa app baru, tanpa
model besar. Aplikasi native yang belum dipetakan mendapat skeleton
persegi + klasifikasi risiko dari label; game canvas terdeteksi
`canvas_only` dan tetap memakai jalur visual. Model grounding besar
hanya dipertimbangkan sebagai penasihat layar-unknown bila ada GPU/
endpoint yang terbukti, bukan dependensi inti.
