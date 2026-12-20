"""Supervisor awal untuk Muse: ikuti run lewat daemon, ringkas, tunggu keputusan eksplisit.

Muse adalah supervisor; modul ini hanya alat bantunya. Prinsip:
- TIDAK PERNAH me-resolve otomatis. Resolve hanya dari `Decision` eksplisit yang
  menyebut `escalation_id` yang persis sama dengan eskalasi terbuka (keputusan
  basi/salah alamat ditolak), dan "handled" wajib berisi catatan.
- Tidak pernah memulai ulang run atau "mencoba lagi" sendiri. Setelah resolve,
  target dilepas daemon; run berikutnya adalah keputusan Muse.
- Hanya membaca event lewat long-poll /events (tanpa polling sibuk) dan
  berhenti saat run selesai (goal / eskalasi / stop / abort) atau tenggat habis.

API Python:
    sup = Supervisor(socket_path)
    run_id, cursor = sup.start_run("browser-job.json", {"type": "browser", ...})
    summary = sup.follow(run_id, since=cursor, timeout=120)   # dict JSON-able
    if summary["decision_required"]:
        pkt = summary["escalation"]            # paket eskalasi terstruktur
        d = Decision.parse({"escalation_id": pkt["escalation_id"],
                            "decision": "abort", "note": "login wajib pengguna"})
        sup.resolve(d, expect_code=pkt["code"])

CLI (keluaran: satu objek JSON per baris, field "type"):
    python3 supervisor.py [--socket S] run PLAYBOOK (--sim SKEN | --http URL | --cli FILE
            | --browser URL | --adapter JSON) [--timeout S]
            [--decide-stdin | --decision-file PATH [--decision-timeout S]]
        -> {"type":"summary",...}; bila eskalasi dan sumber keputusan diberikan:
           {"type":"decision_request","escalation":{...}} lalu membaca SATU keputusan
           JSON {"escalation_id","decision":"abort"|"handled","note"} dari stdin (satu
           baris) atau dari file (ditunggu sampai muncul), lalu {"type":"resolved",...}.
           EOF / JSON tidak valid / id tidak cocok -> tidak ada resolve, eskalasi tetap
           terbuka ({"type":"decision_rejected"}).
    python3 supervisor.py follow RUN_ID [--timeout S]
    python3 supervisor.py pending                    # paket semua eskalasi terbuka
    python3 supervisor.py show ESC_ID
    python3 supervisor.py decide ESC_ID --decision abort|handled --note TEKS [--expect-code C]
    python3 supervisor.py decide --decision-file PATH [--expect-code C]

Kode keluar: 0 goal / keputusan diterapkan; 1 error HTTP daemon; 2 tidak bisa
terhubung; 3 run berakhir bukan goal dan eskalasi MASIH TERBUKA (perlu keputusan);
4 tenggat follow habis; 5 run bukan goal dan keputusan sudah diterapkan (termasuk
eskalasi yang sudah di-resolve sebelum follow); 6 run berhenti tanpa eskalasi
(stopped); 7 keputusan ditolak (input tidak valid / id
tidak cocok / kode tidak cocok).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, TextIO

import cli
from daemon import default_socket_path

DECISIONS = ("abort", "handled")
_ESC_RE = re.compile(r"^esc-[0-9a-f]{12}$")
_RUN_RE = re.compile(r"^run-[0-9a-f]{12}$")
MAX_NOTE = 500
GUIDANCE = ("Perantara sudah berhenti dan TIDAK melanjutkan run. 'abort' = tandai run batal; "
            "'handled' = sudah ditangani di luar perantara (catatan wajib). Keduanya melepas "
            "target; run baru adalah keputusan terpisah. State sensitif (login, pembayaran, "
            "CAPTCHA) wajib keputusan pengguna; jangan pernah memasukkan kredensial lewat perantara.")


class DecisionError(ValueError):
    pass


@dataclass(frozen=True)
class Decision:
    escalation_id: str
    decision: str
    note: str

    @staticmethod
    def parse(obj: Any) -> "Decision":
        if not isinstance(obj, Mapping):
            raise DecisionError("keputusan wajib objek JSON")
        extra = set(obj) - {"escalation_id", "decision", "note"}
        if extra:
            raise DecisionError(f"kunci tidak dikenal: {sorted(extra)}")
        eid, dec, note = obj.get("escalation_id"), obj.get("decision"), obj.get("note", "")
        if not isinstance(eid, str) or not _ESC_RE.match(eid):
            raise DecisionError("escalation_id wajib 'esc-<12 hex>'")
        if dec not in DECISIONS:
            raise DecisionError(f"decision wajib salah satu {list(DECISIONS)}")
        if not isinstance(note, str) or len(note) > MAX_NOTE:
            raise DecisionError(f"note wajib string <= {MAX_NOTE} karakter")
        if dec == "handled" and not note.strip():
            raise DecisionError("decision 'handled' wajib note yang menjelaskan penanganannya")
        return Decision(eid, dec, note)

    @staticmethod
    def loads(text: str) -> "Decision":
        try:
            obj = json.loads(text)
        except ValueError as e:
            raise DecisionError(f"JSON keputusan tidak valid: {e}") from None
        return Decision.parse(obj)


def _packet(esc: Mapping[str, Any]) -> dict:
    """Paket eskalasi ringkas dan stabil untuk Muse."""
    return {
        "escalation_id": esc["id"], "status": esc["status"], "run_id": esc["run_id"],
        "target": esc["target"], "code": esc["code"], "reason": esc["reason"],
        "sensitive": esc["code"] == "sensitive",
        "playbook": esc.get("playbook"), "state": esc.get("state"),
        "rule_state": esc.get("rule_state"), "last_action": esc.get("last_action"),
        "last_action_ok": esc.get("last_action_ok"),
        "available_actions": esc.get("available_actions", []),
        "last_observation": esc.get("last_observation"),
        "transitions": esc.get("transitions", []), "opened_ts": esc.get("opened_ts"),
        "resolution": esc.get("resolution"),
        "allowed_decisions": list(DECISIONS),
        "decision_template": {"escalation_id": esc["id"], "decision": "abort|handled",
                              "note": "alasan/penanganan"},
        "guidance": GUIDANCE,
    }


class Supervisor:
    def __init__(self, socket_path: str, *, timeout: float = 10.0,
                 request: Callable[..., Any] = cli.request):
        self.sock = socket_path
        self.timeout = timeout
        self._req = request

    def _get(self, path: str, timeout: float | None = None) -> dict:
        return self._req(self.sock, "GET", path, None, timeout or self.timeout)

    def _post(self, path: str, body: Any) -> dict:
        return self._req(self.sock, "POST", path, body, self.timeout)

    # ---------------- run

    def start_run(self, playbook: str, adapter: Mapping[str, Any]) -> tuple[str, int]:
        """Mulai run; kembalikan (run_id, kursor event SEBELUM run dimulai)."""
        cursor = self._get("/status")["head_seq"]
        out = self._post("/runs", {"playbook": playbook, "adapter": dict(adapter)})
        return out["run"]["run_id"], cursor

    def follow(self, run_id: str, *, since: int | None = None, timeout: float = 120.0,
               on_event: Callable[[dict], None] | None = None) -> dict:
        """Ikuti event run sampai selesai lewat long-poll. Kembalikan ringkasan."""
        if not _RUN_RE.match(run_id):
            raise ValueError("run_id tidak valid")
        deadline = time.monotonic() + timeout
        if since is None:
            since = self._get("/status")["head_seq"]   # kursor dulu, baru cek status
        seen = 0
        finished = self._get(f"/runs/{run_id}")["run"]["status"] != "running"
        while not finished:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._summary(run_id, seen, timed_out=True)
            wait = min(remaining, 25.0)
            r = self._req(self.sock, "GET", f"/events?since={since}&wait={wait:.3f}&limit=500",
                          None, wait + self.timeout)
            if r.get("cursor_ahead"):
                since = r["head"]
                continue
            for e in r["events"]:
                if e.get("run_id") != run_id:
                    continue
                seen += 1
                if on_event is not None:
                    on_event(e)
                if e.get("type") in ("run_finished", "run_aborted"):
                    finished = True
            since = r["next"]
            if r.get("truncated") or not r["events"]:
                # Event mungkin terlewat (ring terpotong) atau tidak ada event: cek status langsung.
                finished = finished or self._get(f"/runs/{run_id}")["run"]["status"] != "running"
        return self._summary(run_id, seen, timed_out=False)

    def _summary(self, run_id: str, seen: int, *, timed_out: bool) -> dict:
        run = self._get(f"/runs/{run_id}")["run"]
        esc = None
        if run.get("escalation_id"):
            esc = self.escalation(run["escalation_id"])
        status = run["status"]
        if timed_out and status == "running":
            kind = "timeout"
        elif status == "goal":
            kind = "goal"
        elif esc is not None:
            kind = "escalation"
        else:
            kind = {"stopped": "stopped", "aborted": "aborted"}.get(status, "error")
        return {
            "type": "summary", "kind": kind, "run_id": run_id, "status": status,
            "code": run.get("code"), "reason": run.get("reason"), "target": run.get("target"),
            "playbook": run.get("playbook"), "state": run.get("state"),
            "steps": run.get("steps"), "elapsed_s": run.get("elapsed_s"),
            "transitions": (run.get("transitions") or [])[-10:], "events_seen": seen,
            "decision_required": esc is not None and esc["status"] == "open",
            "escalation": esc,
        }

    # ---------------- eskalasi

    def escalation(self, esc_id: str) -> dict:
        if not _ESC_RE.match(esc_id):
            raise ValueError("escalation_id tidak valid")
        for e in self._get("/escalations?all=1")["escalations"]:
            if e["id"] == esc_id:
                return _packet(e)
        raise KeyError(f"eskalasi {esc_id} tidak dikenal")

    def pending(self) -> list[dict]:
        return [_packet(e) for e in self._get("/escalations")["escalations"]]

    def attention(self, wait: float = 0.0) -> dict:
        """Satu kanal multi-run: eskalasi terbuka terurut prioritas/usia.

        Level-triggered dari daemon /attention; tidak me-resolve apa pun.
        """
        wait = min(max(wait, 0.0), 30.0)
        out = self._req(self.sock, "GET", f"/attention?wait={wait:.3f}", None,
                        wait + self.timeout)
        return {"type": "attention", "head_seq": out.get("head_seq"),
                "summary": out.get("summary") or {},
                "escalations": [_packet(e) | {"priority": e.get("priority"),
                                               "age_s": e.get("age_s")}
                                 for e in out.get("attention") or []]}

    def resolve(self, decision: Decision, *, expect_code: str | None = None) -> dict:
        """Terapkan keputusan EKSPLISIT. Eskalasi wajib ada, masih terbuka, dan (opsional)
        berkode sama dengan yang dilihat pengambil keputusan."""
        if not isinstance(decision, Decision):
            raise DecisionError("resolve hanya menerima Decision")
        pkt = self.escalation(decision.escalation_id)
        if pkt["status"] != "open":
            raise DecisionError(f"eskalasi {decision.escalation_id} sudah di-resolve")
        if expect_code is not None and pkt["code"] != expect_code:
            raise DecisionError(f"kode eskalasi {pkt['code']!r} != yang diharapkan {expect_code!r}")
        out = self._post(f"/escalations/{decision.escalation_id}/resolve",
                         {"abort": decision.decision == "abort", "note": decision.note})
        return {"type": "resolved", "escalation_id": decision.escalation_id,
                "decision": decision.decision, "note": decision.note,
                "escalation": _packet(out["escalation"])}


# --------------------------------------------------------------------------
# Sumber keputusan untuk CLI

def read_decision_file(path: str, timeout: float) -> Decision:
    """Tunggu file keputusan muncul (milik uid ini, bukan symlink, tidak bisa ditulis
    grup/lainnya, <= 4 KiB), lalu parse."""
    # Dibuka SEKALI dengan O_NOFOLLOW|O_NONBLOCK lalu fstat pada fd yang sama: tidak ada
    # jendela antara pemeriksaan dan pembacaan (symlink/FIFO yang ditukar ditolak).
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            break
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                raise DecisionError(f"file keputusan tidak muncul dalam {timeout}s") from None
            time.sleep(0.1)
        except OSError as e:   # ELOOP = symlink, dll.
            raise DecisionError(f"file keputusan wajib file biasa (bukan symlink): "
                                f"{type(e).__name__}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DecisionError("file keputusan wajib file biasa (bukan symlink/dir/FIFO)")
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise DecisionError("file keputusan wajib milik uid ini dan tidak bisa ditulis "
                                "grup/lainnya")
        if st.st_size > 4096:
            raise DecisionError("file keputusan > 4 KiB")
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise DecisionError("file keputusan > 4 KiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DecisionError("file keputusan bukan UTF-8") from None
    return Decision.loads(text)


def read_decision_line(stream: TextIO) -> Decision:
    line = stream.readline(8192)
    if not line:
        raise DecisionError("stdin EOF: tidak ada keputusan")
    return Decision.loads(line)


def _emit(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), flush=True)


def _adapter(a: argparse.Namespace) -> dict:
    n = sum(1 for x in (a.sim, a.http, a.cli, a.browser, a.adapter) if x)
    if n != 1:
        raise SystemExit("pilih tepat satu: --sim / --http / --cli / --browser / --adapter")
    if a.adapter:
        return json.loads(a.adapter)
    if a.sim:
        return {"type": "sim", "scenario": a.sim}
    if a.http:
        return {"type": "http", "base_url": a.http, "actions": "fixture_job"}
    if a.cli:
        return {"type": "cli", "profile": "fixture_job", "state_file": a.cli}
    return {"type": "browser", "profile": "fixture_web", "base_url": a.browser}


def _decide_and_resolve(sup: Supervisor, pkt: dict, get: Callable[[], Decision]) -> int:
    _emit({"type": "decision_request", "escalation": pkt})
    try:
        d = get()
        if d.escalation_id != pkt["escalation_id"]:
            raise DecisionError(f"escalation_id {d.escalation_id} tidak cocok dengan "
                                f"{pkt['escalation_id']}")
        _emit(sup.resolve(d, expect_code=pkt["code"]))
        return 5
    except DecisionError as e:
        _emit({"type": "decision_rejected", "escalation_id": pkt["escalation_id"],
               "error": str(e), "escalation_open": True})
        return 3


def main(argv: list[str] | None = None, stdin: TextIO | None = None) -> int:
    ap = argparse.ArgumentParser(description="Supervisor awal Muse untuk daemon perantara live")
    ap.add_argument("--socket", default=default_socket_path())
    sub = ap.add_subparsers(dest="cmd", required=True)
    rn = sub.add_parser("run")
    rn.add_argument("playbook")
    for flag in ("--sim", "--http", "--cli", "--browser", "--adapter"):
        rn.add_argument(flag)
    rn.add_argument("--timeout", type=float, default=120.0)
    src = rn.add_mutually_exclusive_group()
    src.add_argument("--decide-stdin", action="store_true")
    src.add_argument("--decision-file")
    rn.add_argument("--decision-timeout", type=float, default=300.0)
    fo = sub.add_parser("follow")
    fo.add_argument("run_id")
    fo.add_argument("--timeout", type=float, default=120.0)
    sub.add_parser("pending")
    at = sub.add_parser("attention")
    at.add_argument("--wait", type=float, default=0.0)
    sh = sub.add_parser("show")
    sh.add_argument("esc_id")
    de = sub.add_parser("decide")
    de.add_argument("esc_id", nargs="?")
    de.add_argument("--decision", choices=DECISIONS)
    de.add_argument("--note", default="")
    de.add_argument("--decision-file")
    de.add_argument("--expect-code")
    a = ap.parse_args(argv)
    sup = Supervisor(a.socket)
    stdin = stdin or sys.stdin
    try:
        if a.cmd in ("run", "follow"):
            if a.cmd == "run":
                run_id, cursor = sup.start_run(a.playbook, _adapter(a))
                _emit({"type": "run_started", "run_id": run_id})
            else:
                run_id, cursor = a.run_id, None
            s = sup.follow(run_id, since=cursor, timeout=a.timeout)
            _emit(s)
            if s["kind"] == "goal":
                return 0
            if s["kind"] == "timeout":
                return 4
            if not s["decision_required"]:
                # Eskalasi ada tetapi sudah di-resolve (mis. follow belakangan) = 5, bukan
                # "berhenti tanpa eskalasi".
                return 5 if s["escalation"] is not None else 6
            if a.cmd == "run" and a.decide_stdin:
                return _decide_and_resolve(sup, s["escalation"], lambda: read_decision_line(stdin))
            if a.cmd == "run" and a.decision_file:
                return _decide_and_resolve(sup, s["escalation"], lambda: read_decision_file(
                    a.decision_file, a.decision_timeout))
            return 3
        if a.cmd == "pending":
            _emit({"type": "pending", "escalations": sup.pending()})
            return 0
        if a.cmd == "attention":
            _emit(sup.attention(a.wait))
            return 0
        if a.cmd == "show":
            _emit({"type": "escalation", "escalation": sup.escalation(a.esc_id)})
            return 0
        if a.cmd == "decide":
            try:
                if a.decision_file:
                    if a.esc_id or a.decision:
                        raise DecisionError("--decision-file tidak boleh digabung ESC_ID/--decision")
                    d = read_decision_file(a.decision_file, 0)
                else:
                    if not a.esc_id or not a.decision:
                        raise DecisionError("butuh ESC_ID dan --decision (atau --decision-file)")
                    d = Decision.parse({"escalation_id": a.esc_id, "decision": a.decision,
                                        "note": a.note})
                _emit(sup.resolve(d, expect_code=a.expect_code))
                return 0
            except DecisionError as e:
                _emit({"type": "decision_rejected", "error": str(e)})
                return 7
    except cli.DaemonError as e:
        _emit({"type": "error", "status": e.status, "body": e.body})
        return 1
    except (KeyError, ValueError) as e:
        _emit({"type": "error", "error": str(e)})
        return 1
    except (FileNotFoundError, ConnectionRefusedError, PermissionError) as e:
        print(json.dumps({"type": "error", "error": f"tidak bisa terhubung ke {a.socket}: "
                                                   f"{type(e).__name__}"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
