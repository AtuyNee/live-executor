"""Probe UIAutomator XML -> skeleton persegi (offline, tanpa perangkat).

Untuk aplikasi Android native yang belum dipetakan: dump XML memberi
bounds + text/content-desc + clickable. Modul ini mengubahnya menjadi
Element skeleton dengan klasifikasi risiko konservatif.

Temuan data real Settings (22 Des 2026): label menu ada di node ANAK
(TextView), sedangkan parent clickable-nya tanpa label. Probe lama
mengklasifikasi parent itu reversible dan menghasilkan 0 kandidat
safe dari 39 elemen. Perbaikan: label keturunan non-clickable
digabungkan ke ancestor clickable terdekat, dan node anak yang sudah
terserap tidak lagi menjadi elemen info terpisah. Anak clickable
(mis. tombol hapus di dalam baris) tetap elemen sendiri dan labelnya
TIDAK mencemari parent.

Klasifikasi (prinsip pemilik: menu aplikasi memang dibuat untuk
diklik; verifikasi ketat hanya akibat berisiko):
- label berbahaya (bayar/hapus/kirim/login/gacha/upgrade/refill/dll)
  -> gated, tidak pernah diklik otomatis;
- label iklan/popup promosi -> gated (tombol tutup palsu);
- konfirmasi (OK/ya/setuju/izinkan/lanjutkan) dan toggle/switch/
  checkable (mengubah keadaan) -> reversible, verifikasi ringan;
- clickable berlabel lain -> navigate safe (navigasi menu normal);
- clickable tanpa label -> reversible;
- tidak clickable -> info/view_only, tidak masuk kandidat aksi.

Game/cloud streaming canvas biasanya hanya memberi satu node penuh
layar; itu terdeteksi canvas_only dan tidak menghasilkan kandidat —
jalur frame/skeleton yang dipakai di sana, bukan dump XML.
Dump UIAutomator nyata terukur 3,6-4,1 detik: hanya probe AWAL
aplikasi native, tidak pernah verifikasi per hop. Dump juga intervensi
terhadap accessibility: pada satu Redmi 13C/MIUI (26 Des 2026) idle
tanpa dump stabil, sedangkan dump terkontrol menyebabkan
unbind/reconnect sekitar 1,7-2,7 detik. Semua dump nyata wajib lewat
`run_uiautomator_dump` dan `bridge_policy.DumpGate`.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from bridge_policy import DumpContext, DumpGate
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
CONFIRM_WORDS = {
    "ok", "yes", "confirm", "allow", "agree", "continue",
    "ya", "setuju", "izinkan", "lanjutkan", "konfirmasi",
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


def _own_label(node) -> str:
    parts = [node.get("text", ""), node.get("content-desc", "")]
    return " ".join(p.strip() for p in parts if p and p.strip())


def _is_toggle(node) -> bool:
    cls = node.get("class", "")
    return (node.get("checkable") == "true"
            or cls.endswith(("Switch", "CheckBox", "ToggleButton",
                             "RadioButton")))


def _classify(label: str, clickable: bool,
              toggle: bool = False) -> tuple[str, str]:
    low = f" {label.lower()} "
    if any(w in low for w in GATED_WORDS):
        return "unknown", "gated"
    if any(w in low for w in AD_WORDS):
        return "dismiss", "gated"
    if not clickable:
        return "view_only", "forbidden"
    if toggle:
        return "confirm", "reversible"
    if not label:
        return "navigate", "reversible"
    words = set(re.findall(r"[a-z]+", label.lower()))
    if words & CONFIRM_WORDS and not (words & SAFE_WORDS):
        return "confirm", "reversible"
    # Berlabel dan bukan gated/iklan/konfirmasi/toggle: navigasi menu
    # normal. Developer membuatnya untuk diklik; jangan verifikasi
    # berlapis. Label ambigu tetap tertangkap aturan di atas.
    return "navigate", "safe"


def parse_uiautomator_xml(xml_text: str, screen_w: int,
                          screen_h: int) -> ProbeResult:
    """Parse dump XML UIAutomator menjadi Element skeleton relatif.

    Label keturunan non-clickable digabungkan ke ancestor clickable
    terdekat (pola Settings: baris clickable + TextView anak).
    """
    if screen_w <= 0 or screen_h <= 0:
        raise ValueError("ukuran layar wajib positif")
    root = ET.fromstring(xml_text)
    nodes = list(root.iter("node"))
    elements: list[Element] = []
    used_ids: set[str] = set()
    clickable_fullscreen = 0

    def descendant_labels(node) -> list[str]:
        """Label keturunan, berhenti di anak clickable (elemen sendiri)."""
        out: list[str] = []
        for child in node:
            if child.tag != "node":
                continue
            if child.get("clickable") == "true":
                continue  # subtree anak clickable bukan label parent
            lab = _own_label(child)
            if lab:
                out.append(lab)
            out.extend(descendant_labels(child))
        return out

    def emit(node, label: str, child_labels: list[str]) -> None:
        nonlocal clickable_fullscreen
        m = _BOUNDS.match(node.get("bounds", ""))
        if not m:
            return
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        w, h = x2 - x1, y2 - y1
        if w <= 0 or h <= 0:
            return
        clickable = node.get("clickable") == "true"
        if clickable and w >= screen_w * 0.95 and h >= screen_h * 0.95:
            clickable_fullscreen += 1
        if not clickable and not label:
            return
        function, risk = _classify(label, clickable, _is_toggle(node))
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:48]
        eid = slug or f"node_{len(elements)}"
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
            info={"label": label, "child_labels": child_labels,
                  "class": node.get("class", ""),
                  "resource_id": node.get("resource-id", ""),
                  "source": "uiautomator"},
            evidence={"probe": "uiautomator_xml"},
        ))

    def walk(node, inside_clickable: bool) -> None:
        for child in node:
            if child.tag != "node":
                continue
            clickable = child.get("clickable") == "true"
            if clickable:
                child_labels = descendant_labels(child)
                own = _own_label(child)
                label = " ".join([own] + child_labels).strip() \
                    if own else " ".join(child_labels)
                emit(child, label, child_labels)
                # Anak clickable bersarang tetap elemen sendiri.
                walk(child, inside_clickable=True)
            elif inside_clickable:
                # Labelnya sudah terserap ancestor clickable; hanya
                # cari clickable bersarang di bawahnya.
                walk(child, inside_clickable=True)
            else:
                emit(child, _own_label(child), [])
                walk(child, inside_clickable=False)

    walk(root, inside_clickable=False)
    canvas_only = len(nodes) <= 3 and clickable_fullscreen >= 1
    if canvas_only:
        elements = [e for e in elements if e.risk != "safe"]
    return ProbeResult(tuple(elements), canvas_only, len(nodes))


def run_uiautomator_dump(runner, gate: DumpGate, context: DumpContext, *,
                         now: float, screen_w: int, screen_h: int) -> dict:
    """Satu-satunya jalur dump nyata di repo ini.

    `runner(argv)` menjalankan argv tetap sesudah `adb -s <serial>` dan
    mengembalikan XML dump sebagai string. Gate dipanggil sebelum
    runner; penolakan tidak menjalankan apa pun. Intervensi selalu
    tercatat di gate, termasuk penolakan.
    """
    decision = gate.allow_dump(context, now=now)
    if not decision.allowed:
        return {
            "ok": False,
            "refused": True,
            "reason": decision.reason,
            "intervention": dict(decision.intervention),
        }
    try:
        xml_text = runner(("shell", "uiautomator", "dump", "/dev/tty"))
        # adb menambahkan trailer "UI hierchary dumped to: /dev/tty"
        # sesudah dokumen XML; potong ke elemen hierarchy utuh.
        start = xml_text.find("<hierarchy")
        end = xml_text.rfind("</hierarchy>")
        if start < 0 or end < start:
            raise ValueError("output dump tidak memuat hierarchy XML")
        result = parse_uiautomator_xml(
            xml_text[start:end + len("</hierarchy>")], screen_w, screen_h)
    except Exception as exc:
        return {
            "ok": False,
            "refused": False,
            "reason": "dump_failed",
            "error": exc.__class__.__name__,
            "intervention": dict(decision.intervention),
        }
    return {
        "ok": True,
        "refused": False,
        "reason": decision.reason,
        "intervention": dict(decision.intervention),
        "summary": result.summary(),
        "elements": [
            {
                "id": element.id,
                "rect": list(element.rect),
                "kind": element.kind,
                "function": element.function,
                "risk": element.risk,
                "label": element.info.get("label", ""),
            }
            for element in result.elements
        ],
    }
