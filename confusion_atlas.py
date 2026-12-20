"""Confusion matrix atlas terhadap frame sesi nyata yang sudah ada.

Setiap template state harus menang di frame miliknya dan kalah di frame
state lain. Menangkap template yang dipelajari dari frame salah
(mis. state_a dari frame-b.png) sebelum dipakai bertindak.

Jalankan: python3 confusion_atlas.py [atlas.json]
Keluar 0 bila semua frame milik sendiri terklasifikasi benar.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from android_live import Atlas
from perception import Frame


def load_frame_png(path: Path, work=(800, 360)) -> Frame:
    from PIL import Image
    im = Image.open(path).convert("L")
    if im.size != work:
        im = im.resize(work)
    return Frame(work[0], work[1], im.tobytes())


def confusion(atlas_path: str) -> dict:
    atlas = Atlas.load(atlas_path)
    clf = atlas.classifier()
    rows, ok = {}, True
    for state, data in sorted(atlas.states.items()):
        ff = data.get("frame_file", "")
        if not ff or not Path(ff).exists():
            rows[state] = {"frame_file": ff, "result": "frame_hilang"}
            ok = False
            continue
        cls = clf.classify(load_frame_png(Path(ff)))
        scores = {k: round(v, 3) for k, v in sorted(cls.scores.items())}
        rows[state] = {"frame_file": ff, "classified": cls.state,
                       "confidence": round(cls.confidence, 3),
                       "reason": cls.reason, "scores": scores}
        if cls.state != state:
            ok = False
    return {"ok": ok, "rows": rows}


if __name__ == "__main__":
    result = confusion(sys.argv[1] if len(sys.argv) > 1
                       else "atlas.json")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["ok"] else 1)
