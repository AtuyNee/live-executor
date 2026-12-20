"""Fixture CLI lokal (stdlib saja) untuk menguji CliJsonAdapter.

Bukan aplikasi nyata: state machine job/wizard yang sama dengan
fixture_server.py, tetapi disimpan di FILE STATE dan diakses lewat proses
pendek per perintah — persis pola "API/CLI lokal" (mis. alat status +
alat aksi). Mandiri: tidak mengimpor modul project, karena dijalankan dengan
`python3 -I` (tanpa direktori skrip di sys.path).

    python3 fixture_cli.py --state FILE init [--initial home] [--faults JSON]
    python3 fixture_cli.py --state FILE status
        -> stdout {"state", "confidence", "seq", "age_s", "facts"}; exit 0
    python3 fixture_cli.py --state FILE act <aksi> [--if-state S]
        -> exit 0 {"ok": true, "state", "seq"}   aksi DITERAPKAN sebelum exit
           exit 3 {"ok": false, "error"}        ditolak tanpa efek
           exit 2                               pemakaian salah
    python3 fixture_cli.py --state FILE log     -> {"actions": [...], "state", "seq"}
    python3 fixture_cli.py --state FILE fault JSON   (gabung fault; {} = hapus semua)

Aksi: open_job, fill_details, submit, dismiss_popup.
State: home -open_job-> loading -(loading_s)-> wizard_details -fill_details->
wizard_confirm -submit-> submitting -(submitting_s)-> done. Overlay
popup_notice (ditutup dismiss_popup) dan login_required (sensitif).

Fault (di file state, key "faults"; "scope": status|act|all, "count": N):
  sleep_ms, hang_s (tidur lama; menguji kill timeout), exit_code (keluar
  dengan kode itu tanpa efek), bad_json, flood (cetak N byte; menguji batas
  output), confidence, leak_secret, spawn_child (anak tidur lama di grup
  proses yang sama, PID ditulis ke path nilai fault; menguji kill grup), echo_env (laporkan nama variabel
  env yang terlihat), stale_s (laporkan snapshot lama dengan age_s jujur).
  Persisten: ignore_actions, loading_s, submitting_s, popup_on_enter,
  login_on_enter.
Konkurensi: setiap perintah memegang flock pada FILE.lock; tulis atomik
(file sementara + os.replace).
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ACTIONS = ("open_job", "fill_details", "submit", "dismiss_popup")
BASE_STATES = ("home", "loading", "wizard_details", "wizard_confirm", "submitting", "done")
TRANSITIONS = {
    ("home", "open_job"): "loading",
    ("wizard_details", "fill_details"): "wizard_confirm",
    ("wizard_confirm", "submit"): "submitting",
}
AUTO = {"loading": ("wizard_details", "loading_s"), "submitting": ("done", "submitting_s")}
DEFAULT_TIMING = {"loading_s": 0.1, "submitting_s": 0.1}
ONE_SHOT = ("sleep_ms", "hang_s", "exit_code", "bad_json", "flood", "confidence",
            "leak_secret", "spawn_child", "echo_env", "stale_s")
EXIT_REJECTED = 3
LOG_MAX = 500


def fixture_commands(state_file: str | os.PathLike, python: str = sys.executable
                     ) -> tuple[list[str], dict[str, list[str]]]:
    """argv status + peta argv aksi untuk CliJsonAdapter (argv tetap, tanpa shell)."""
    base = [python, "-I", str(Path(__file__).resolve()), "--state", str(state_file)]
    return base + ["status"], {a: base + ["act", a] for a in ACTIONS}


def init_state(path: str | os.PathLike, initial: str = "home", faults: dict | None = None) -> None:
    if initial not in BASE_STATES:
        raise ValueError(f"state awal tidak dikenal: {initial!r}")
    now = time.time()
    st = {"base": initial, "since": now, "overlay": None, "seq": 0, "faults": dict(faults or {}),
          "history": [[now, 0, initial]], "actions": []}
    _write(Path(path), st)


def _write(p: Path, st: dict) -> None:
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, p)


def _reported(st: dict) -> str:
    return st["overlay"] or st["base"]


def _record(st: dict, t: float) -> None:
    if _reported(st) != st["history"][-1][2]:
        st["seq"] += 1
        st["history"].append([t, st["seq"], _reported(st)])
        del st["history"][:-200]


def _enter(st: dict, new: str, t: float) -> None:
    st["base"], st["since"] = new, t
    f = st["faults"]
    if f.get("login_on_enter") == new:
        st["overlay"] = "login_required"
    elif f.get("popup_on_enter") == new and st["overlay"] is None:
        st["overlay"] = "popup_notice"
        f.pop("popup_on_enter")
    _record(st, t)


def _advance(st: dict, now: float) -> None:
    while st["base"] in AUTO:
        nxt, key = AUTO[st["base"]]
        due = st["since"] + float(st["faults"].get(key, DEFAULT_TIMING[key]))
        if due > now:
            return
        _enter(st, nxt, due)


def _active_faults(st: dict, cmd: str) -> dict:
    f = st["faults"]
    if f.get("scope", "all") not in ("all", cmd):
        return {}
    active = {k: f[k] for k in ONE_SHOT if k in f}
    if active and "count" in f:
        f["count"] -= 1
        if f["count"] <= 0:
            for k in ONE_SHOT + ("count", "scope"):
                f.pop(k, None)
    return active


def _out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _apply_pre(f: dict, save) -> int | None:
    """Fault sebelum efek. Kembalikan exit code bila perintah harus berhenti.
    save() dipanggil dulu agar konsumsi fault (count) tetap tersimpan walau
    proses ini nanti dibunuh karena timeout."""
    if f:
        save()
    if f.get("spawn_child"):
        # Anak di grup proses yang sama, mewarisi stdout: tanpa kill grup,
        # pipa tidak pernah EOF dan pemanggil bisa macet.
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
        Path(str(f["spawn_child"])).write_text(str(child.pid))
    if f.get("hang_s"):
        time.sleep(float(f["hang_s"]))
    if f.get("sleep_ms"):
        time.sleep(float(f["sleep_ms"]) / 1000)
    if f.get("flood"):
        sys.stdout.write("x" * int(f["flood"]))
        sys.stdout.flush()
        return 0
    if f.get("exit_code"):
        sys.stderr.write("fault exit_code\n")
        return int(f["exit_code"])
    if f.get("bad_json"):
        sys.stdout.write('{"state": "home", "seq": ')
        return 0
    return None


def cmd_status(st: dict, now: float, save) -> int:
    f = _active_faults(st, "status")
    code = _apply_pre(f, save)
    if code is not None:
        return code
    stale = float(f.get("stale_s", 0) or 0)
    if stale > 0:
        t = now - stale
        state, seq = st["history"][0][2], st["history"][0][1]
        for ht, hs, hst in st["history"]:
            if ht <= t:
                state, seq = hst, hs
        age = time.time() - t
    else:
        state, seq, age = _reported(st), st["seq"], time.time() - now
    facts: dict = {"screen": state}
    if f.get("leak_secret"):
        facts["session_token"] = "palsu-bukan-rahasia-123"
        facts["profile"] = {"password": "palsu", "name": "uji"}
    if f.get("echo_env"):
        facts["env_keys"] = sorted(os.environ)
    _out({"state": state, "confidence": float(f.get("confidence", 1.0)), "seq": seq,
          "age_s": round(max(0.0, age), 6), "facts": facts})
    return 0


def cmd_act(st: dict, now: float, name: str, if_state: str | None, save) -> int:
    f = _active_faults(st, "act")
    cur = _reported(st)
    entry = {"t": now, "action": name, "if_state": if_state, "state_before": cur,
             "applied": False}
    st["actions"].append(entry)
    del st["actions"][:-LOG_MAX]
    code = _apply_pre(f, save)
    if code is not None:
        entry["result"] = f"fault_exit_{code}"
        return code
    if name not in ACTIONS:
        entry["result"] = "unknown_action"
        _out({"ok": False, "error": "unknown_action"})
        return EXIT_REJECTED
    if if_state is not None and if_state != cur:
        entry["result"] = "precondition_failed"
        _out({"ok": False, "error": "precondition_failed", "state": cur, "seq": st["seq"]})
        return EXIT_REJECTED
    if st["faults"].get("ignore_actions"):
        pass
    elif st["overlay"] == "popup_notice" and name == "dismiss_popup":
        st["overlay"] = None
        _record(st, now)
    elif st["overlay"] is None and (cur, name) in TRANSITIONS:
        _enter(st, TRANSITIONS[(cur, name)], now)
    else:
        entry["result"] = "not_applicable"
        _out({"ok": False, "error": "not_applicable", "state": cur, "seq": st["seq"]})
        return EXIT_REJECTED
    entry["applied"], entry["result"], entry["state_after"] = True, "ok", _reported(st)
    _out({"ok": True, "state": _reported(st), "seq": st["seq"]})
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[0] != "--state":
        sys.stderr.write(__doc__.splitlines()[0] + "\n")
        return 2
    path, cmd, rest = Path(args[1]), args[2], args[3:]
    if cmd == "init":
        initial, faults = "home", {}
        while rest:
            k = rest.pop(0)
            if k == "--initial" and rest:
                initial = rest.pop(0)
            elif k == "--faults" and rest:
                faults = json.loads(rest.pop(0))
            else:
                return 2
        init_state(path, initial, faults)
        return 0
    lock_fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        st = json.loads(path.read_text(encoding="utf-8"))
        now = time.time()
        _advance(st, now)

        def save() -> None:
            _write(path, st)
        if cmd == "status" and not rest:
            code = cmd_status(st, now, save)
        elif cmd == "act" and rest:
            name, if_state = rest[0], None
            if rest[1:3] and rest[1] == "--if-state" and len(rest) == 3:
                if_state = rest[2]
            elif len(rest) != 1:
                return 2
            code = cmd_act(st, now, name, if_state, save)
        elif cmd == "log" and not rest:
            _out({"actions": st["actions"], "state": _reported(st), "seq": st["seq"]})
            code = 0
        elif cmd == "fault" and len(rest) == 1:
            new = json.loads(rest[0])
            if new:
                st["faults"].update(new)
            else:
                st["faults"].clear()
            _out({"ok": True, "faults": st["faults"]})
            code = 0
        else:
            return 2
        _write(path, st)
        return code
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
