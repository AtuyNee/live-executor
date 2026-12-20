"""CLI untuk daemon perantara live (lewat Unix socket, stdlib saja).

    python3 cli.py [--socket PATH] status
    python3 cli.py events [--since N] [--wait S] [--limit N] [--follow]
    python3 cli.py run PLAYBOOK (--sim SKENARIO [--target sim:x] [--loading-s X]
                                 | --http URL | --cli STATE_FILE | --browser URL
                                 | --adapter JSON) [--wait]
        --browser URL = {"type": "browser", "profile": "fixture_web", "base_url": URL}
        (Chromium headless lokal; URL wajib http://127.0.0.1:<port>/ fixture_web)
    python3 cli.py runs [RUN_ID]
    python3 cli.py stop RUN_ID
    python3 cli.py escalations [--all]
    python3 cli.py resolve ESC_ID (--abort | --handled) [--note TEKS]

Keluaran JSON ke stdout. Kode keluar: 0 sukses (run --wait: goal), 1 error
HTTP dari daemon, 2 tidak bisa terhubung, 3 run --wait berakhir bukan goal.
`events --follow` mencetak satu event JSON per baris sampai Ctrl-C.
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import sys
from typing import Any
from urllib.parse import urlencode

from daemon import default_socket_path


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 10.0):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.unix_path)
        except OSError:
            s.close()
            raise
        self.sock = s


class DaemonError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"HTTP {status}: {body}")
        self.status, self.body = status, body


def request(sock: str, method: str, path: str, body: Any = None, timeout: float = 10.0) -> Any:
    """Kirim satu request ke daemon. Status >= 400 -> DaemonError."""
    conn = UnixHTTPConnection(sock, timeout)
    try:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        obj = json.loads(raw.decode("utf-8")) if raw else {}
        if resp.status >= 400:
            raise DaemonError(resp.status, obj)
        return obj
    finally:
        conn.close()


def get_events(sock: str, since: int = 0, wait: float = 0.0, limit: int = 500) -> dict:
    q = urlencode({"since": since, "wait": wait, "limit": limit})
    return request(sock, "GET", f"/events?{q}", timeout=wait + 10)


def wait_run(sock: str, run_id: str, timeout: float = 120.0) -> dict:
    """Tunggu run selesai lewat long-poll /events; kembalikan rekaman run."""
    import time
    deadline = time.monotonic() + timeout
    # Kursor diambil SEBELUM cek status: run_finished sesudahnya pasti membangunkan long-poll.
    since = request(sock, "GET", "/status")["head_seq"]
    while True:
        rec = request(sock, "GET", f"/runs/{run_id}")["run"]
        if rec["status"] != "running":
            return rec
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"run {run_id} belum selesai dalam {timeout}s")
        r = get_events(sock, since, min(remaining, 25))
        since = r["next"] if not r.get("cursor_ahead") else r["head"]


def _adapter_spec(a: argparse.Namespace) -> dict:
    if a.adapter:
        return json.loads(a.adapter)
    if a.sim:
        spec: dict[str, Any] = {"type": "sim", "scenario": a.sim}
        if a.target:
            spec["target"] = a.target
        if a.loading_s is not None:
            spec["loading_s"] = a.loading_s
        return spec
    if a.http:
        return {"type": "http", "base_url": a.http, "actions": "fixture_job"}
    if a.cli:
        return {"type": "cli", "profile": "fixture_job", "state_file": a.cli}
    if a.browser:
        return {"type": "browser", "profile": "fixture_web", "base_url": a.browser}
    raise SystemExit("pilih salah satu: --sim / --http / --cli / --browser / --adapter")


def _print(obj: Any, compact: bool = False) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=None if compact else 2))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CLI daemon perantara live")
    ap.add_argument("--socket", default=default_socket_path())
    ap.add_argument("--compact", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    ev = sub.add_parser("events")
    ev.add_argument("--since", type=int, default=0)
    ev.add_argument("--wait", type=float, default=0.0)
    ev.add_argument("--limit", type=int, default=500)
    ev.add_argument("--follow", action="store_true")
    rn = sub.add_parser("run")
    rn.add_argument("playbook")
    rn.add_argument("--sim")
    rn.add_argument("--target")
    rn.add_argument("--loading-s", type=float, dest="loading_s")
    rn.add_argument("--http")
    rn.add_argument("--cli")
    rn.add_argument("--browser", help="base_url fixture_web loopback (Chromium headless)")
    rn.add_argument("--adapter", help="spesifikasi adapter JSON lengkap")
    rn.add_argument("--wait", action="store_true", help="tunggu run selesai")
    rs = sub.add_parser("runs")
    rs.add_argument("run_id", nargs="?")
    st = sub.add_parser("stop")
    st.add_argument("run_id")
    es = sub.add_parser("escalations")
    es.add_argument("--all", action="store_true")
    rv = sub.add_parser("resolve")
    rv.add_argument("esc_id")
    g = rv.add_mutually_exclusive_group(required=True)
    g.add_argument("--abort", action="store_true")
    g.add_argument("--handled", action="store_true")
    rv.add_argument("--note", default="")
    a = ap.parse_args(argv)
    s = a.socket
    try:
        if a.cmd == "status":
            _print(request(s, "GET", "/status"), a.compact)
        elif a.cmd == "events":
            if not a.follow:
                _print(get_events(s, a.since, a.wait, a.limit), a.compact)
            else:
                since = a.since
                try:
                    while True:
                        r = get_events(s, since, 25, a.limit)
                        for e in r["events"]:
                            print(json.dumps(e, ensure_ascii=False), flush=True)
                        since = r["head"] if r.get("cursor_ahead") else r["next"]
                except KeyboardInterrupt:
                    return 0
        elif a.cmd == "run":
            out = request(s, "POST", "/runs", {"playbook": a.playbook,
                                                "adapter": _adapter_spec(a)})
            if not a.wait:
                _print(out, a.compact)
            else:
                rec = wait_run(s, out["run"]["run_id"])
                _print({"ok": rec["status"] == "goal", "run": rec}, a.compact)
                return 0 if rec["status"] == "goal" else 3
        elif a.cmd == "runs":
            path = f"/runs/{a.run_id}" if a.run_id else "/runs"
            _print(request(s, "GET", path), a.compact)
        elif a.cmd == "stop":
            _print(request(s, "POST", f"/runs/{a.run_id}/stop", {}), a.compact)
        elif a.cmd == "escalations":
            _print(request(s, "GET", "/escalations" + ("?all=1" if a.all else "")), a.compact)
        elif a.cmd == "resolve":
            _print(request(s, "POST", f"/escalations/{a.esc_id}/resolve",
                           {"abort": bool(a.abort), "note": a.note}), a.compact)
    except DaemonError as e:
        _print({"ok": False, "status": e.status, **(e.body if isinstance(e.body, dict) else
                                                     {"body": e.body})}, a.compact)
        return 1
    except (FileNotFoundError, ConnectionRefusedError, PermissionError) as e:
        print(json.dumps({"ok": False, "error": f"tidak bisa terhubung ke {s}: "
                                                f"{type(e).__name__}"}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
