"""Skeleton visual: layar -> persegi elemen berlabel (20 Des 2026).

Lapisan di atas atlas fingerprint layar (android_live.Atlas):
- Lapis 1 fingerprint: "saya di layar apa?" (checks ROI atlas, sudah ada).
- Lapis 2 skeleton (modul ini): "elemen apa saja di layar ini, fungsinya,
  risikonya, koordinat perseginya, dan alur (wireflow) ke mana?"
- Lapis 3 wireflow: graf yang DITURUNKAN dari elements[].flow, bukan
  ditulis terpisah, agar tidak ada dua sumber kebenaran.

Prinsip keamanan:
- Deny-by-default: elemen yang tidak ada di skeleton = forbidden.
- risk ditulis manusia/review, TIDAK pernah dipelajari dari kebiasaan.
  Migrasi dari atlas v1 (titik) memberi risk=forbidden sampai direview;
  pemetaan risiko hasil review diberikan eksplisit oleh pemanggil.
- Persegi dilabeli sekali dari frame nyata; program memverifikasi
  presence/enabled_when (sidik ROI) pada frame yang sama sebelum tap.
  Deteksi persegi otomatis dari piksel game Unity tidak diandalkan.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from perception import Frame, RoiSignature, roi_signature

KINDS = {"button", "icon_button", "tab", "close", "list_item", "banner",
         "info", "input"}
FUNCTIONS = {"navigate", "dismiss", "confirm", "claim_free", "view_only",
             "purchase", "gacha", "stage_start", "upgrade", "refill",
             "login", "unknown"}
RISKS = {"safe", "reversible", "gated", "forbidden"}
RISK_ORDER = {"safe": 0, "reversible": 1, "gated": 2, "forbidden": 3}
# Fungsi yang tidak boleh pernah berisiko di bawah gated, apa pun kata file.
GATED_FUNCTIONS = {"purchase", "gacha", "stage_start", "upgrade",
                   "refill", "login"}


class SkeletonError(ValueError):
    pass


@dataclass(frozen=True)
class RoiSig:
    roi: tuple[int, int, int, int]  # piksel frame kerja
    mean: float | None = None
    std: float | None = None
    dhash: int | None = None
    tol: float = 12.0

    def matches(self, frame: Frame) -> bool:
        """True hanya bila sidik lengkap dan ROI cocok. Sidik belum
        dipelajari (None) = tidak bisa dibuktikan terlihat = False."""
        if self.mean is None or self.std is None or self.dhash is None:
            return False
        try:
            sig = roi_signature(frame, self.roi)
        except Exception:
            return False
        return (abs(sig.mean - self.mean) <= self.tol
                and abs(sig.std - self.std) <= self.tol
                and (sig.dhash ^ self.dhash).bit_count() <= 12)


@dataclass(frozen=True)
class Element:
    id: str
    rect: tuple[float, float, float, float]  # x,y,w,h relatif 0..1
    kind: str = "button"
    function: str = "unknown"
    risk: str = "forbidden"
    tap: tuple[float, float] | None = None
    region: str = ""
    presence: RoiSig | None = None
    enabled_when: RoiSig | None = None
    info: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    flow: dict = field(default_factory=dict)  # expect, timeout_ms, back_to
    evidence: dict = field(default_factory=dict)

    @property
    def tap_xy(self) -> tuple[float, float]:
        if self.tap is not None:
            return self.tap
        x, y, w, h = self.rect
        return (x + w / 2, y + h / 2)

    @property
    def expect(self) -> tuple[str, ...]:
        return tuple(self.flow.get("expect", ()))


@dataclass
class Screen:
    id: str
    elements: dict[str, Element] = field(default_factory=dict)
    regions: dict[str, tuple[float, float, float, float]] = field(
        default_factory=dict)
    forbidden: tuple[str, ...] = ()
    view_only: bool = False  # di layar ini semua default forbidden kecuali back/close


@dataclass
class Skeleton:
    screens: dict[str, Screen] = field(default_factory=dict)
    version: int = 2
    work_size: tuple[int, int] = (800, 360)

    # -- wireflow turunan -------------------------------------------------
    def edges(self) -> list[tuple[str, str, str, str]]:
        """(dari_screen, element_id, ke_screen, risk) untuk semua flow."""
        out = []
        for scr in self.screens.values():
            for el in scr.elements.values():
                for dst in el.expect:
                    out.append((scr.id, el.id, dst, el.risk))
        return out

    def plan_route(self, start: str, goal: str, *,
                   max_risk: str = "reversible") -> list[tuple[str, str]] | None:
        """BFS rute terpendek [(screen, element_id), ...] yang hanya
        melewati edge berisiko <= max_risk. None bila tidak ada rute aman.
        Elemen gated/forbidden tidak pernah masuk rute otomatis."""
        if max_risk not in ("safe", "reversible"):
            raise SkeletonError("rute otomatis hanya safe/reversible")
        limit = RISK_ORDER[max_risk]
        if start == goal:
            return []
        from collections import deque
        prev: dict[str, tuple[str, str] | None] = {start: None}
        q = deque([start])
        while q:
            cur = q.popleft()
            scr = self.screens.get(cur)
            if scr is None:
                continue
            for el in scr.elements.values():
                if RISK_ORDER[el.risk] > limit:
                    continue
                for dst in el.expect:
                    if dst not in prev:
                        prev[dst] = (cur, el.id)
                        if dst == goal:
                            route, node = [], dst
                            while prev[node] is not None:
                                p, eid = prev[node]  # type: ignore[misc]
                                route.append((p, eid))
                                node = p
                            return list(reversed(route))
                        q.append(dst)
        return None

    def element(self, screen: str, element_id: str) -> Element | None:
        scr = self.screens.get(screen)
        return scr.elements.get(element_id) if scr else None


# --------------------------------------------------------------------------
# Validasi + muat/simpan

def _check_rect(rect, what: str) -> tuple[float, float, float, float]:
    if (not isinstance(rect, (list, tuple)) or len(rect) != 4
            or not all(isinstance(v, (int, float)) and math.isfinite(v)
                       for v in rect)):
        raise SkeletonError(f"{what}: rect wajib [x,y,w,h] bilangan")
    x, y, w, h = (float(v) for v in rect)
    if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1
            and x + w <= 1.001 and y + h <= 1.001):
        raise SkeletonError(f"{what}: rect di luar layar {rect}")
    return (x, y, w, h)


def _roi_sig(d, what: str) -> RoiSig | None:
    if d is None:
        return None
    if not isinstance(d, dict) or "roi" not in d:
        raise SkeletonError(f"{what}: presence/enabled_when wajib dict ber-roi")
    roi = d["roi"]
    if (not isinstance(roi, (list, tuple)) or len(roi) != 4
            or not all(isinstance(v, int) and v >= 0 for v in roi)
            or roi[2] <= 0 or roi[3] <= 0):
        raise SkeletonError(f"{what}: roi piksel tidak valid {roi}")
    return RoiSig(tuple(roi), d.get("mean"), d.get("std"), d.get("dhash"),
                  float(d.get("tol", 12.0)))


def skeleton_from_dict(data: dict) -> Skeleton:
    if not isinstance(data, dict) or data.get("version") != 2:
        raise SkeletonError("skeleton wajib version 2")
    screens: dict[str, Screen] = {}
    for sid, sdata in data.get("screens", {}).items():
        elements: dict[str, Element] = {}
        for edata in sdata.get("elements", []):
            eid = edata.get("id")
            if not eid or eid in elements:
                raise SkeletonError(f"{sid}: id elemen kosong/duplikat {eid!r}")
            kind = edata.get("kind", "button")
            function = edata.get("function", "unknown")
            risk = edata.get("risk", "forbidden")
            if kind not in KINDS:
                raise SkeletonError(f"{sid}.{eid}: kind {kind!r} tidak dikenal")
            if function not in FUNCTIONS:
                raise SkeletonError(f"{sid}.{eid}: function {function!r}")
            if risk not in RISKS:
                raise SkeletonError(f"{sid}.{eid}: risk {risk!r}")
            if function in GATED_FUNCTIONS and RISK_ORDER[risk] < RISK_ORDER["gated"]:
                raise SkeletonError(
                    f"{sid}.{eid}: fungsi {function} tidak boleh risk={risk}")
            if function == "unknown" and risk != "forbidden":
                raise SkeletonError(f"{sid}.{eid}: fungsi unknown wajib forbidden")
            tap = edata.get("tap")
            if tap is not None:
                if (not isinstance(tap, (list, tuple)) or len(tap) != 2
                        or not all(0 <= float(v) <= 1 for v in tap)):
                    raise SkeletonError(f"{sid}.{eid}: tap di luar layar")
                tap = (float(tap[0]), float(tap[1]))
            elements[eid] = Element(
                id=eid, rect=_check_rect(edata.get("rect"), f"{sid}.{eid}"),
                kind=kind, function=function, risk=risk, tap=tap,
                region=edata.get("region", ""),
                presence=_roi_sig(edata.get("presence"), f"{sid}.{eid}"),
                enabled_when=_roi_sig(edata.get("enabled_when"), f"{sid}.{eid}"),
                info=edata.get("info", {}), data=edata.get("data", {}),
                flow=edata.get("flow", {}), evidence=edata.get("evidence", {}))
        regions = {name: _check_rect(r, f"{sid}.regions.{name}")
                   for name, r in sdata.get("regions", {}).items()}
        screens[sid] = Screen(id=sid, elements=elements, regions=regions,
                              forbidden=tuple(sdata.get("forbidden", ())),
                              view_only=bool(sdata.get("view_only", False)))
    # expect wajib menunjuk screen yang ada (atau screen tujuan yang memang
    # belum dipetakan harus dinyatakan eksplisit di unmapped_screens).
    unmapped = set(data.get("unmapped_screens", []))
    for scr in screens.values():
        for el in scr.elements.values():
            for dst in el.expect:
                if dst not in screens and dst not in unmapped:
                    raise SkeletonError(
                        f"{scr.id}.{el.id}: expect {dst!r} bukan screen dikenal")
    ws = data.get("work_size", [800, 360])
    return Skeleton(screens=screens, version=2,
                    work_size=(int(ws[0]), int(ws[1])))


def load_skeleton(path: str | Path) -> Skeleton:
    return skeleton_from_dict(json.loads(Path(path).read_text()))


# --------------------------------------------------------------------------
# Migrasi atlas v1 (titik) -> skeleton v2 (persegi), deny-by-default

# Ukuran persegi bawaan hasil migrasi per jenis titik atlas.
_DEFAULT_RECT = (0.05, 0.11)


def migrate_atlas_v1(atlas: dict, *, reviewed: dict | None = None,
                     view_only_screens: frozenset = frozenset()) -> dict:
    """Ubah dict atlas v1 menjadi dict skeleton v2.

    reviewed: {(screen, element_id): {"function":..., "risk":...,
    "rect":[x,y,w,h]}} hasil review manusia/Muse. Tanpa review, elemen
    menjadi function=unknown, risk=forbidden: terlihat di peta, tidak
    bisa disentuh otomatis. Aksi atlas 'tap_view_only' menjadi layar
    tujuan view_only dan elemennya gated.
    """
    reviewed = reviewed or {}
    screens, unmapped = {}, set()
    for sid, sdata in atlas.get("states", {}).items():
        elements = []
        for eid, el in sdata.get("elements", {}).items():
            x, y = float(el["x"]), float(el["y"])
            w, h = _DEFAULT_RECT
            rect = [max(0.0, x - w / 2), max(0.0, y - h / 2), w, h]
            rev = reviewed.get((sid, eid), {})
            function = rev.get("function", "unknown")
            risk = rev.get("risk", "forbidden")
            if el.get("action") == "tap_view_only" and "risk" not in rev:
                function, risk = "view_only", "gated"
            dst = el.get("to")
            if dst and dst not in atlas.get("states", {}):
                unmapped.add(dst)
            elements.append({
                "id": eid, "rect": rev.get("rect", rect), "tap": [x, y],
                "kind": rev.get("kind", "button"), "function": function,
                "risk": risk,
                "info": {"label": rev.get("label", eid),
                         "desc": rev.get("desc", "")},
                "flow": {"expect": [dst] if dst else [],
                         "timeout_ms": rev.get("timeout_ms", 5000)},
                "evidence": {"source": "migrasi atlas v1",
                             "reviewed": bool(rev)},
            })
        screens[sid] = {"elements": elements,
                        "forbidden": sdata.get("forbidden", []),
                        "view_only": sid in view_only_screens}
    return {"version": 2, "work_size": atlas.get("work_size", [800, 360]),
            "screens": screens, "unmapped_screens": sorted(unmapped)}
