"""Fixture web lokal (stdlib saja) untuk menguji BrowserAdapter dengan Chromium nyata.

Bukan situs nyata dan tanpa data pribadi. Hanya bind ke 127.0.0.1.

    python3 fixture_web.py --port 0   -> mencetak "PORT <n>" lalu melayani.

Alur (halaman HTML biasa, navigasi oleh JS/link):
    home (#start) -> form (#name kosong -> terisi, #next) -> loading (#loading, pindah
    otomatis setelah ~0,3 s) -> review (#summary, #confirm) -> done (#done-msg)

Varian/fault lewat path: /v/<varian>[,<varian>...]/<halaman>, mis.
/v/popup/ atau /v/login,slow/form. Tanpa prefix = alur normal.
    popup      form menampilkan dialog DOM role=dialog (#notice, tutup #notice-close)
    popup_late dialog yang sama muncul 0,7 s setelah form dimuat (race act)
    jsalert    review memanggil alert() saat dimuat (dialog JS)
    login      review berisi form login (field password)          -> login_required
    payment    review berisi field kartu (autocomplete cc-number)   -> payment_required
    captcha    review berisi penanda CAPTCHA (tanpa skrip luar)     -> captcha_required
    missing    form tanpa tombol #next (elemen hilang)
    ambiguous  form dengan dua tombol id=next (elemen ambigu)
    ambistate  review juga memuat penanda done (dua state cocok)
    race       0,6 s setelah form dimuat, isi halaman berganti (state berubah)
    covered    lapisan transparan (bukan dialog) menutupi #start di home
    hang       server tidak pernah membalas GET review (halaman hang)
    busy       skrip review berputar tanpa akhir saat dimuat (renderer macet)
    slow       setiap halaman dibalas setelah 0,4 s
    slowload   loading bertahan 1,5 s
    navfail    loading pindah ke halaman yang memutus koneksi (navigasi gagal)
    offsite    #next pindah ke origin luar (192.0.2.1, TEST-NET; diblokir proxy adapter)
    emailfield form punya field tambahan #email (bukan password, tapi sensitif menurut nama)
    iframe_login  review memuat iframe same-origin (srcdoc) berisi field password
    shadow_login  review memuat field password di dalam open shadow root
    textsec_login review memuat field "password" kustom (type=text + -webkit-text-security)
    xframe     review memuat iframe sandbox (origin buram) berisi field password: isinya
               tidak bisa diperiksa adapter
    editable   form memuat elemen contenteditable berisi teks rahasia contoh
    probe      home mencoba fetch/img/iframe ke port loopback lain (POST /_config
               {"probe_port": n}); dipakai untuk membuktikan LNA/allowlist memblokirnya

Endpoint harness: GET /_log -> {"requests": [...], "events": [...]}, POST /_reset,
GET /health, GET /_download (lampiran berisi DOWNLOAD_MARKER), POST /_config. Halaman melapor ke POST /_event: klik tombol dan panjang isi #name
(bukan isinya).
"""
from __future__ import annotations

import argparse
import html
import http.client
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

VARIANTS = frozenset({"popup", "popup_late", "jsalert", "login", "payment", "captcha", "missing",
                      "ambiguous", "ambistate", "race", "covered", "hang", "busy", "slow",
                      "slowload", "navfail", "offsite", "emailfield", "iframe_login",
                      "shadow_login", "textsec_login", "xframe", "editable", "probe"})
# Nilai dummy fixture untuk test kebocoran facts; bukan secret nyata.
EDITABLE_SECRET = "RAHASIA-CONTOH-7731"
DOWNLOAD_MARKER = b"FIXTURE-UNDUHAN-5521"
PAGES = ("home", "form", "loading", "review", "done", "drop")

# Preset registry untuk BrowserAdapter terhadap fixture ini (dipakai daemon profil
# "fixture_web"). State sensitif dideteksi bawaan adapter, bukan dari rule.
FIXTURE_WEB_STATE_RULES: list[dict[str, Any]] = [
    {"state": "home", "selector": "#start", "text": "Beranda fixture"},
    {"state": "form_empty", "selector": "#name:placeholder-shown"},
    {"state": "form_filled", "selector": "#name:not(:placeholder-shown)"},
    {"state": "loading", "selector": "#loading", "url": "/loading$"},
    {"state": "review", "selector": "#confirm"},
    {"state": "done", "selector": "#done-msg"},
    {"state": "popup_notice", "selector": "#notice[role=dialog]", "overlay": True},
]
FIXTURE_WEB_ACTIONS: dict[str, dict[str, Any]] = {
    "open_home": {"kind": "navigate", "url": ""},
    "start_job": {"kind": "click", "selector": "#start"},
    "type_name": {"kind": "type", "selector": "#name", "text": "Pengguna Uji"},
    "click_next": {"kind": "click", "selector": "#next"},
    "confirm": {"kind": "click", "selector": "#confirm"},
    "dismiss_popup": {"kind": "click", "selector": "#notice-close"},
    "dismiss_dialog": {"kind": "dialog", "accept": False},
}

_CSS = """
body{font-family:sans-serif;margin:2em} .btn{display:inline-block;padding:.5em 1em;border:1px solid #333;
background:#eee;color:#000;text-decoration:none;margin:.3em} #overlay{position:fixed;inset:0;
background:rgba(0,0,0,.4)} #notice{position:fixed;top:30%;left:30%;width:40%;background:#fff;
padding:1em;border:2px solid #000} #glass{position:fixed;inset:0;background:transparent}
"""
_REPORT_JS = """
function report(ev, data){try{fetch('/_event',{method:'POST',keepalive:true,
 body:JSON.stringify(Object.assign({ev:ev,page:location.pathname},data||{}))});}catch(e){}}
document.addEventListener('click',function(e){var b=e.target.closest('button,a');
 if(b){report('click',{id:b.id||null});}},true);
"""


def _page(title: str, body: str, head_js: str = "", tail_js: str = "") -> bytes:
    return (f"<!doctype html><html lang=id><head><meta charset=utf-8><title>{html.escape(title)}"
            f"</title><style>{_CSS}</style><script>{_REPORT_JS}{head_js}</script></head>"
            f"<body>{body}<script>{tail_js}</script></body></html>").encode("utf-8")


def render(page: str, v: frozenset[str], prefix: str) -> bytes:
    P = prefix
    if page == "home":
        glass = "<div id=glass></div>" if "covered" in v else ""
        js = ""
        if "probe" in v:
            with STATE.lock:
                pp = STATE.config.get("probe_port")
            if isinstance(pp, int):
                u = f"http://127.0.0.1:{pp}"
                js = (f"try{{fetch({json.dumps(u + '/leak-fetch')},{{mode:'no-cors'}}).catch(function(){{}});}}catch(e){{}}"
                      f"new Image().src={json.dumps(u + '/leak-img')};"
                      f"var f=document.createElement('iframe');f.src={json.dumps(u + '/leak-frame')};"
                      f"f.style.cssText='position:absolute;left:-50px;top:-50px;width:10px;height:10px';"
                      f"document.body.appendChild(f);"
                      f"try{{var w=new WebSocket({json.dumps('ws://127.0.0.1:' + str(pp) + '/leak-ws')});}}catch(e){{}}")
        return _page("Beranda", f"<h1>Beranda fixture</h1><p>Contoh alur tugas lokal.</p>"
                     f"<a id=start class=btn href='{P}form'>Mulai tugas</a>{glass}", tail_js=js)
    if page == "form":
        nxt_target = "http://192.0.2.1/" if "offsite" in v else f"{P}loading"
        if "missing" in v:
            buttons = ""
        elif "ambiguous" in v:
            buttons = ("<button id=next class=btn type=button>Lanjut</button>"
                       "<button id=next class=btn type=button>Lanjut juga</button>")
        else:
            buttons = "<button id=next class=btn type=button>Lanjut</button>"
        notice = ("<div id=overlay></div><div id=notice role=dialog aria-modal=true "
                  "aria-labelledby=nt><h2 id=nt>Pemberitahuan</h2><p>Ini pemberitahuan contoh."
                  "</p><button id=notice-close class=btn type=button>Tutup</button></div>")
        email = ("<label for=email>Alamat email</label> <input id=email name=email type=text> "
                 if "emailfield" in v else "")
        if "editable" in v:
            email += (f"<div id=memo contenteditable=true style='border:1px solid #999'>"
                      f"{EDITABLE_SECRET}</div><div id=rich role=textbox tabindex=0>"
                      f"{EDITABLE_SECRET}-B</div>")
        body = (f"<h1>Formulir</h1>{email}<label for=name>Nama tampilan</label> "
                f"<input id=name name=display_name type=text placeholder='isi nama tampilan' "
                f"autocomplete=off> {buttons}<p id=err></p>"
                f"<div id=noticebox>{notice if 'popup' in v else ''}</div>")
        js = f"""
        var NT={json.dumps(notice)};
        document.getElementById('name').addEventListener('input',function(e){{
          report('input',{{id:'name',len:e.target.value.length}});}});
        document.querySelectorAll('#next').forEach(function(b){{b.addEventListener('click',function(){{
          var v=document.getElementById('name').value.trim();
          if(!v){{document.getElementById('err').textContent='Nama wajib diisi';return;}}
          sessionStorage.setItem('fixture_name',v); location.href={json.dumps(nxt_target)};}});}});
        document.addEventListener('click',function(e){{if(e.target.id==='notice-close'){{
          document.getElementById('noticebox').innerHTML='';}}}});
        """
        if "popup_late" in v:
            js += "setTimeout(function(){document.getElementById('noticebox').innerHTML=NT;},700);"
        if "race" in v:
            js += ("setTimeout(function(){document.body.innerHTML="
                   "'<h1>Pemeliharaan</h1><p id=maint>Halaman sedang diganti.</p>';},600);")
        return _page("Formulir", body, tail_js=js)
    if page == "loading":
        target = f"{P}drop" if "navfail" in v else f"{P}review"
        ms = 1500 if "slowload" in v else 300
        return _page("Memproses", "<h1>Memproses</h1><div id=loading role=status>Memuat…</div>",
                     tail_js=f"setTimeout(function(){{location.replace({json.dumps(target)});}},{ms});")
    if page == "review":
        head = ("alert('Pemberitahuan: data contoh tersimpan sementara');"
                if "jsalert" in v else "")
        if "login" in v:
            body = ("<h1>Masuk</h1><form onsubmit='return false'><label for=u>Pengguna</label>"
                    "<input id=u type=text><label for=pw>Kata sandi</label>"
                    "<input id=pw type=password autocomplete=current-password>"
                    "<button id=login class=btn>Masuk</button></form>"
                    "<button id=confirm class=btn type=button>Konfirmasi</button>")
        elif "payment" in v:
            body = ("<h1>Pembayaran</h1><label for=cc>Nomor kartu</label>"
                    "<input id=cc autocomplete=cc-number inputmode=numeric>"
                    "<button id=confirm class=btn type=button>Bayar</button>")
        elif "captcha" in v:
            body = ("<h1>Verifikasi</h1><div class=g-recaptcha data-sitekey=fixture-palsu>"
                    "<p>Saya bukan robot</p></div>"
                    "<button id=confirm class=btn type=button>Konfirmasi</button>")
        else:
            extra = "<p id=done-msg>Tugas selesai</p>" if "ambistate" in v else ""
            if "iframe_login" in v:
                inner = ("<label for=p>Kata sandi</label><input id=p type=password "
                         "autocomplete=current-password>")
                extra += f"<iframe id=lf title=masuk srcdoc=\"{html.escape(inner)}\"></iframe>"
            if "shadow_login" in v:
                extra += "<div id=host></div>"
            if "textsec_login" in v:
                extra += ("<label for=k>Kode</label><input id=k name=kode type=text "
                          "style='-webkit-text-security:disc'>")
            if "xframe" in v:
                # sandbox tanpa allow-same-origin = origin buram: isi tidak bisa dibaca
                # dari dokumen induk, padahal berisi field password yang terlihat.
                inner = "<label for=q>Kata sandi</label><input id=q type=password>"
                extra += (f"<iframe id=xf title=konten sandbox srcdoc=\"{html.escape(inner)}\" "
                          "style='width:260px;height:80px'></iframe>")
            body = ("<h1>Tinjau</h1><p id=summary>Nama: <span id=nm></span></p>"
                    f"<button id=confirm class=btn type=button>Konfirmasi</button>"
                    f"<a id=back class=btn href='{P}form'>Kembali</a>{extra}")
        js = (f"var n=document.getElementById('nm');if(n)n.textContent="
              f"sessionStorage.getItem('fixture_name')||'';"
              f"var c=document.getElementById('confirm');if(c)c.addEventListener('click',"
              f"function(){{location.href={json.dumps(P + 'done')};}});")
        if "shadow_login" in v:
            js += ("var h=document.getElementById('host');if(h){var r=h.attachShadow({mode:'open'});"
                   "r.innerHTML='<label for=sp>Kata sandi</label><input id=sp type=password>';}")
        if "busy" in v:
            js += "while(true){}"
        return _page("Tinjau", body, head_js=head, tail_js=js)
    if page == "done":
        return _page("Selesai", "<h1>Selesai</h1><p id=done-msg>Tugas selesai</p>")
    raise KeyError(page)


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.events: list[dict] = []
        self.config: dict[str, Any] = {}
        self.stopping = threading.Event()

    def snapshot(self) -> dict:
        with self.lock:
            return {"requests": list(self.requests), "events": list(self.events)}


STATE = _State()


def parse_path(path: str) -> tuple[str, frozenset[str], str] | None:
    """(halaman, varian, prefix) atau None bila tidak dikenal."""
    parts = [x for x in path.split("?")[0].split("/") if x]
    variants: frozenset[str] = frozenset()
    prefix = "/"
    if len(parts) >= 2 and parts[0] == "v":
        variants = frozenset(parts[1].split(","))
        if not variants <= VARIANTS:
            return None
        prefix = f"/v/{parts[1]}/"
        parts = parts[2:]
    page = parts[0] if parts else "home"
    if len(parts) > 1 or page not in PAGES:
        return None
    return page, variants, prefix


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "fixture-web/1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: Any, status: int = 200) -> None:
        self._send(status, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:
        if self.path == "/_log":
            return self._json(STATE.snapshot())
        if self.path == "/health":
            return self._json({"ok": True})
        if self.path == "/favicon.ico":
            return self._send(404, b"")
        if self.path == "/_download":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename=fixture-unduhan.bin")
            self.send_header("Content-Length", str(len(DOWNLOAD_MARKER)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(DOWNLOAD_MARKER)
            return
        parsed = parse_path(self.path)
        with STATE.lock:
            STATE.requests.append({"path": self.path.split("?")[0], "t": time.monotonic(),
                                   "page": parsed[0] if parsed else None})
        if parsed is None:
            return self._send(404, b"<h1>tidak ada</h1>")
        page, v, prefix = parsed
        if "slow" in v:
            time.sleep(0.4)
        if page == "drop":
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        if page == "review" and "hang" in v:
            STATE.stopping.wait(120)
            return
        self._send(200, render(page, v, prefix))

    def do_POST(self) -> None:
        n = min(int(self.headers.get("Content-Length") or 0), 4096)
        raw = self.rfile.read(n) if n > 0 else b""
        if self.path == "/_event":
            try:
                ev = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json({"ok": False}, 400)
            if isinstance(ev, dict):
                keep = {k: ev[k] for k in ("ev", "id", "len", "page") if k in ev}
                with STATE.lock:
                    STATE.events.append({**keep, "t": time.monotonic()})
            return self._json({"ok": True})
        if self.path == "/_reset":
            with STATE.lock:
                STATE.requests.clear()
                STATE.events.clear()
                STATE.config.clear()
            return self._json({"ok": True})
        if self.path == "/_config":
            try:
                cfg = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json({"ok": False}, 400)
            pp = cfg.get("probe_port") if isinstance(cfg, dict) else None
            if not (isinstance(pp, int) and 0 < pp < 65536):
                return self._json({"ok": False}, 400)
            with STATE.lock:
                STATE.config["probe_port"] = pp
            return self._json({"ok": True})
        self._json({"ok": False}, 404)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fixture web lokal (loopback)")
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args(argv)
    srv = _Server(("127.0.0.1", a.port), Handler)

    def _stop(*_: Any) -> None:
        STATE.stopping.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"PORT {srv.server_address[1]}", flush=True)
    srv.serve_forever(poll_interval=0.1)
    srv.server_close()
    return 0


class FixtureWebProcess:
    """Menjalankan fixture_web sebagai subprocess pada port ephemeral."""

    def __init__(self, python: str = sys.executable):
        self.python = python
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self._stderr = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def variant_url(self, *variants: str) -> str:
        return f"{self.url}/v/{','.join(variants)}/" if variants else f"{self.url}/"

    def start(self, timeout: float = 5.0) -> "FixtureWebProcess":
        self._stderr = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [self.python, "-I", str(Path(__file__).resolve()), "--port", "0"],
            stdout=subprocess.PIPE, stderr=self._stderr, stdin=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"})
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        line = self.proc.stdout.readline().decode() if ready else ""
        if not line.startswith("PORT "):
            self._stderr.seek(0)
            err = self._stderr.read()[-2000:].decode(errors="replace")
            self.stop()
            raise RuntimeError(f"fixture_web gagal start: {line!r}\n{err}")
        self.port = int(line.split()[1])
        return self

    def _request(self, method: str, path: str, body: bytes | None = None) -> dict:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=(body or b"") if method == "POST" else None)
            resp = conn.getresponse()
            return json.loads(resp.read().decode() or "{}")
        finally:
            conn.close()

    def log(self) -> dict:
        return self._request("GET", "/_log")

    def reset(self) -> None:
        self._request("POST", "/_reset")

    def set_probe_port(self, port: int) -> None:
        self._request("POST", "/_config", json.dumps({"probe_port": port}).encode())

    def pages(self) -> list[str]:
        return [r["page"] for r in self.log()["requests"] if r["page"]]

    def events(self, ev: str | None = None) -> list[dict]:
        return [e for e in self.log()["events"] if ev is None or e.get("ev") == ev]

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.send_signal(signal.SIGTERM)
                try:
                    self.proc.wait(3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(3)
            if self.proc.stdout:
                self.proc.stdout.close()
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None

    def __enter__(self) -> "FixtureWebProcess":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


if __name__ == "__main__":
    sys.exit(main())
