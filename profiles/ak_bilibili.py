"""Contoh profil aplikasi (Arknights Bilibili): data, bukan logika kernel.

Atlas/skeleton JSON hasil pemetaan perangkat tertentu TIDAK disertakan
(frame dan koordinatnya spesifik perangkat/akun); buat atlas/skeleton
sendiri untuk perangkatmu. Berkas ini hanya menunjukkan bentuk profil.

Inti global (android_flow/navigator/perception/skeleton) tidak tahu
nama state, paket, koordinat, atau menu Arknights. Semua kekhususan
itu hidup di sini sebagai profil/skeleton/playbook yang bisa diganti
profil aplikasi lain tanpa mengubah alur global.
"""
from android_flow import FlowProfile

PACKAGE = "com.hypergryph.arknights.bilibili"
ATLAS_FILE = "atlas-ak-bilibili.json"
SKELETON_FILE = "skeleton-ak-bilibili.json"
MAIN_STATE = "ak_main"
LOADING_STATE = "ak_loading"
CONNECTING_STATE = "ak_connecting"
MAIL_STATE = "ak_mail"
FLOW = FlowProfile(
    wait_states=frozenset({CONNECTING_STATE, "ak_connecting_progress", "ak_loading_tip"}),
    resume_states=frozenset({
        LOADING_STATE, CONNECTING_STATE, "ak_connecting_progress", "ak_loading_tip", MAIN_STATE,
        "ak_announcement", "ak_signin", "ak_reward_popup", MAIL_STATE, "ak_base", "ak_base_menu",
    }),
)
# Popup dikenal -> persegi tutup/kembali (koordinat relatif profil).
KNOWN_POPUPS = {
    "ak_announcement": (0.88, 0.085),
    "ak_signin": (0.88, 0.085),
    "ak_reward_popup": (0.5, 0.90),
    MAIL_STATE: (0.035, 0.07),
    "ak_base_exit_confirm": (0.676, 0.708),
    "ak_base": (0.135, 0.07),
    "ak_base_menu": (0.285, 0.40),
    "ak_squads": (0.035, 0.07),
    "ak_operators": (0.035, 0.07),
}
# Contoh tur menu aman: (nama, x, y) dari skeleton main profil ini.
TOUR = [
    ("missions", 0.65, 0.865), ("friends", 0.23, 0.825),
    ("squads", 0.65, 0.455), ("operators", 0.83, 0.455),
    ("terminal", 0.74, 0.20), ("base", 0.825, 0.865),
]
MAIL_TAP = (0.132, 0.07)
BACK_TAP = (0.035, 0.07)
START_TAP = (0.5, 0.93)
VIEW_ONLY_SCREENS = frozenset({"ak_store", "ak_recruit", "ak_headhunting"})
FORBIDDEN = ["pull", "recruit_confirm", "buy", "refill", "upgrade", "stage_start"]
