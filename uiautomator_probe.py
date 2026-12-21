"""Probe UIAutomator XML -> skeleton persegi (offline, tanpa perangkat).

Untuk aplikasi Android native yang belum dipetakan: dump XML memberi
bounds + text/content-desc + clickable. Modul ini mengubahnya menjadi
Element skeleton dengan klasifikasi risiko konservatif:

- label berbahaya (bayar/hapus/kirim/login/gacha/upgrade/refill/dll)
  -> gated, tidak pernah diklik otomatis;
- label iklan/popup promosi -> gated (hati-hati, tombol tutup palsu);
- navigasi normal (menu/tab/back/close/detail/cari/dll) -> safe;
- clickable tanpa label jelas -> reversible (verifikasi ringan);
- tidak clickable -> info/view_only, tidak masuk kandidat aksi.

Game canvas (Unity dsb) biasanya hanya memberi satu node penuh layar;
itu terdeteksi sebagai canvas_only dan tidak menghasilkan kandidat —
jalur visual/skeleton tetap yang dipakai di sana.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from skeleton import Element

_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

GATED_WORDS = {
    "pay", "buy", "purchase", "checkout", "delete", "remove", "send",
    "login", "sign in", "password", "gacha", "pull", "upgrade",
    "refill", "top up", "subscribe", "bayar", "beli", "hapus",
    "kirim", "masuk akun", "berlangganan", "isi ulang",
}
AD_WORDS = {
    "ad", "ads", "advertisement", "sponsored", "promo", "iklan",
    "bersponsor", "install now", "play now", "claim reward",
    "watch ad", "tonton iklan",
}
SAFE_WORDS = {
    "back", "close", "menu", "home", "search", "settings", "profile",
    "detail", "details", "next", "previous", "tab", "inbox", "mail",
    "kembali", "tutup", "beranda", "cari", "pengaturan", "profil",
    "berikutnya", "sebelumnya", "kotak masuk", "pesan",
}


@dataclass(frozen=True)
class ProbeResult:
    elements: tuple[Element, ...]
    canvas_only: bool
    node_count: int

    @property
    def safe_candidates(self) -> tuple[Element, ...]:
        return tuple(e for e in self.elements if e.risk == "safe")

    def summary(self) -> dict:
        return {
            "node_count": self.node_count,
            "canvas_only": self.canvas_only,
            "elements": len(self.elements),
            "safe": sum(e.risk == "safe" for e in self.elements),
            "reversible": sum(e.risk == "reversible" for e in self.elements),
            "gated": sum(e.risk == "gated" for e in self.elements),
        }


def _label(node) -> str:
    parts = [node.get("text", ""), node.get("content-desc", "")]
    return " ".join(p.strip() for p in parts if p and p.strip())


def _classify(label: str, clickable: bool) -> tuple[str, str]:
    low = f" {label.lower()} "
    if any(w in low for w in GATED_WORDS):
        return "unknown", "gated"
    if any(w in low for w in AD_WORDS):
        return "dismiss", "gated"
    if not clickable:
        return "view_only", "forbidden"
    if any(w in low for w in SAFE_WORDS):
        return "navigate", "safe"
    return "navigate", "reversible"


def parse_uiautomator_xml(xml_text: str, screen_w: int,
                          screen_h: int) -> ProbeResult:
    """Parse dump XML UIAutomator menjadi Element skeleton relatif."""
    if screen_w <= 0 or screen_h <= 0:
        raise ValueError("ukuran layar wajib positif")
    root = ET.fromstring(xml_text)
    nodes = list(root.iter("node"))
    elements: list[Element] = []
    used_ids: set[str] = set()
    clickable_fullscreen = 0
    for i, node in enumerate(nodes):
        m = _BOUNDS.match(node.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        w, h = x2 - x1, y2 - y1
        if w <= 0 or h <= 0:
            continue
        clickable = node.get("clickable") == "true"
        if clickable and w >= screen_w * 0.95 and h >= screen_h * 0.95:
            clickable_fullscreen += 1
        label = _label(node)
        if not clickable and not label:
            continue
        function, risk = _classify(label, clickable)
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        eid = slug or f"node_{i}"
        base, n = eid, 2
        while eid in used_ids:
            eid = f"{base}_{n}"; n += 1
        used_ids.add(eid)
        kind = "close" if function == "dismiss" else (
            "button" if clickable else "info")
        elements.append(Element(
            id=eid,
            rect=(x1 / screen_w, y1 / screen_h, w / screen_w, h / screen_h),
            kind=kind, function=function, risk=risk,
            info={"label": label, "class": node.get("class", ""),
                  "resource_id": node.get("resource-id", ""),
                  "source": "uiautomator"},
            evidence={"probe": "uiautomator_xml"},
        ))
    canvas_only = len(nodes) <= 3 and clickable_fullscreen >= 1
    if canvas_only:
        elements = [e for e in elements if e.risk != "safe"]
    return ProbeResult(tuple(elements), canvas_only, len(nodes))
