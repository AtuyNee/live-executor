"""BrowserAdapter: adapter browser nyata (Chromium headless lokal lewat CDP).

Tahap 4. Stdlib saja: proses Chromium sebagai subprocess, klien CDP lewat pipa
sendiri (cdp.py). Kontrak kernel sama dengan adapter lain (kernel.Adapter).

Proses & isolasi
- Satu adapter = satu proses Chromium (`ChromiumProcess`) dengan direktori
  sementara berisi profil baru (tanpa cookie/riwayat/akun), HOME/XDG/TMP
  dialihkan ke sana, env minimal (env daemon tidak diwariskan), sesi proses
  baru. close() idempoten: tutup pipa, SIGKILL seluruh grup proses, bunuh sisa
  proses yang cmdline-nya menyebut direktori itu, hapus direktori.
- DevTools TANPA port TCP: --remote-debugging-pipe, satu ujung socketpair Unix
  dipetakan ke fd 3/4 Chromium (cdp.py). Hanya proses ini yang bisa
  mengendalikan browser. Bila proses ini mati (juga SIGKILL), Chromium membaca
  EOF dan keluar sendiri; direktori profil yatim dibersihkan
  `sweep_stale_profiles()` saat daemon start.
- Saat euid == 0, Chromium dijalankan sebagai uid khusus tak berakun
  (DEFAULT_BROWSER_UID, bukan nobody/pemilik biner) dan DENGAN sandbox
  (namespace + seccomp-bpf, terverifikasi di lingkungan pengembangan). --no-sandbox hanya bila
  diminta eksplisit (no_sandbox=True) dan tidak boleh digabung allow_remote.
- Jaringan luar diblokir sebagai lapisan kedua: --proxy-server ke port mati di
  loopback (Chromium otomatis mem-bypass proxy untuk loopback), sehingga
  halaman yang mencoba memuat/redirect ke luar gagal tanpa trafik. Akibatnya
  allow_remote saat ini TIDAK bisa memuat situs nyata (sengaja, belum didukung).
- Sebagian build Chromium menolak start tanpa kebijakan domain WebGL;
  adapter memberi kebijakan KOSONG (WebGL tidak diizinkan di domain mana pun).
- Unduhan ditolak lewat Browser.setDownloadBehavior; bila gagal, start gagal.

Observasi (observe)
- Snapshot diambil dengan satu Runtime.evaluate di *isolated world* (dunia JS
  terpisah dari skrip halaman, seperti content script), sehingga skrip halaman
  tidak bisa menimpa fungsi yang dipakai snapshot. DOM-nya tetap milik halaman.
- Isi: url, title, readyState, elemen interaktif yang terlihat (role eksplisit
  atau implisit, nama aksesibel pendekatan, teks, selector stabil bila unik,
  enabled, sensitif), heading, dialog DOM yang terlihat.
- Klasifikasi (urutan): dialog JS (dari event CDP) -> about:blank ->
  origin di luar allowlist / halaman error = unknown -> deteksi sensitif
  bawaan (captcha_required, payment_required, login_required; tidak bisa
  ditimpa konfigurasi; diperiksa juga di open shadow root dan iframe
  same-origin; field password kustom = type=password, -webkit-text-security,
  atau nama/label password/OTP) -> frame terlihat yang isinya tidak bisa
  dibaca (lintas-origin/error) = unknown(opaque_frame) -> state_rules
  overlay -> dialog DOM tak dikenal
  (`dialog_open`) -> state_rules halaman. Lebih dari satu state cocok =
  unknown (ambigu). Tidak ada yang cocok = unknown. readyState "loading"
  membatasi confidence ke 0,6.
- Dialog JS (alert/confirm) -> state `js_dialog` (bisa ditangani playbook
  lewat aksi kind "dialog"); prompt/beforeunload -> unknown; pesan dialog
  yang menyebut password/kartu/captcha -> state sensitif.
- Kegagalan apa pun (timeout CDP, socket putus, browser mati, renderer crash,
  halaman macet) -> Observation unknown confidence 0 dengan facts.error.
- facts tersaring: tanpa nilai input sama sekali (termasuk field biasa,
  contenteditable, role textbox/searchbox/combobox/spinbutton), query string
  URL dibuang, kunci mirip secret disaring (sanitize_facts). Teks halaman
  biasa (judul, heading, nama tombol/link) TETAP dilaporkan.

Aksi (act)
- capabilities = nama aksi di konfigurasi `actions` (allowlist). Aksi di luar
  allowlist ditolak TANPA panggilan CDP.
- click/type: SATU Runtime.evaluate yang melakukan klasifikasi ulang penuh +
  semua cek + aksi dalam satu task JS (tidak bisa disela skrip/layout halaman):
  state wajib == Action.rule_state (race observe->act ditolak), bukan
  unknown/sensitif, elemen tepat satu, terlihat, enabled, tidak tertutup
  elemen lain (elementFromPoint), berada di dalam dialog bila ada dialog
  terbuka (tidak ada klik buta di bawah popup). type hanya ke input
  teks/textarea non-sensitif. Event klik/ketik berasal dari DOM
  (isTrusted=false) dan tanpa user activation (userGesture=false, sehingga
  window.open/unduhan yang butuh gesture tidak terpicu) — harga atomisitas;
  situs yang menuntut event tepercaya belum didukung.
- Bila dialog JS terbuka, Runtime.evaluate tertahan di renderer. Karena itu
  aksi membawa tenggat jam dinding: bila skrip baru sempat jalan setelah
  tenggat (dialog ditutup belakangan), ia menolak dirinya sendiri. Dialog
  yang muncul saat menunggu balasan aksi -> ok=False "efek tidak diketahui".
- navigate: URL dari konfigurasi, divalidasi saat konstruksi (http/https,
  tanpa kredensial, origin di allowlist; default hanya origin base_url).
  Prasyarat dicek dengan evaluate tanpa efek lalu Page.navigate (dua langkah:
  tidak atomik, didokumentasikan). errorText -> ok=False.
- dialog: Page.handleJavaScriptDialog, hanya bila dialog JS memang terbuka,
  bertipe alert/confirm, dan (opsional) pesannya memuat teks yang ditentukan.
  accept=true WAJIB message_contains (tidak ada "ya" buta atas confirm apa pun).

Waktu
- captured_at = saat permintaan snapshot dikirim (batas bawah konservatif;
  observe dan act berurutan lewat lock, jadi observe yang dimulai setelah
  act kembali pasti melihat efeknya). Tidak pernah mundur.
- sent_at = saat balasan aksi diterima (aksi pasti sudah dijalankan).
- seq naik setiap observe() (termasuk yang gagal).
- timeout_s adapter (total per observe/act) wajib < observe/act_timeout_s
  playbook agar kegagalan tampil sebagai unknown/ok=False, bukan wedged.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urljoin, urlsplit

from cdp import CDPError, CDPInterrupted, CDPSession, PipeTransport, TransportError
from http_adapter import _is_loopback, sanitize_facts
from kernel import Action, ActResult, Clock, Observation, RealClock
from playbook import UNKNOWN

DEFAULT_CHROME = (os.environ.get("LIVE_EXECUTOR_CHROME")
                  or shutil.which("chromium") or shutil.which("chromium-browser")
                  or shutil.which("google-chrome") or shutil.which("google-chrome-stable")
                  or "/opt/meta-chromium/chrome")  # fallback lingkungan Muse
_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_DETAIL_MAX = 200
MAX_FACTS_BYTES = 6144
# Navigasi tertunda lebih lama dari ini: coba snapshot lagi (pengaman bila event
# penutup navigasi tidak pernah datang). Navigasi yang benar-benar macet tetap timeout.
NAV_PROBE_AFTER_S = 2.0
SENSITIVE_DETECTED = ("captcha_required", "payment_required", "login_required")
_DIALOG_SENSITIVE = (
    ("captcha_required", re.compile(r"(?i)captcha|bukan robot|not a robot")),
    ("payment_required", re.compile(r"(?i)kartu|card|cvv|cvc|payment|pembayaran|bayar")),
    ("login_required", re.compile(r"(?i)password|kata ?sandi|\bsandi\b|login|sign ?in|\botp\b|"
                                  r"kode verifikasi")),
)
_WEBGL_POLICY = b"hatch-webgl-allowed-domains-v1\n"   # daftar kosong: WebGL ditolak di semua domain
_RULE_KEYS = {"state", "url", "selector", "text", "absent", "overlay", "confidence", "note"}
_ACTION_KEYS = {"click": {"selector"}, "type": {"selector", "text"}, "navigate": {"url"},
                "dialog": {"accept", "message_contains"}}

# Regex yang dipakai skrip snapshot (sintaks kompatibel JS dan Python).
SENSITIVE_FIELD_RE = (r"pass|pwd|sandi|otp|one-time|token|secret|rahasia|card|kartu|cc-|cvv|cvc|"
                      r"\bpin\b|ssn|iban|rekening|user|email|e-mail|login|akun|account|phone|telp")
PAYMENT_FIELD_RE = (r"card.?number|cardnumber|cc-?(num|number|csc|exp|name)|\bcvv\b|\bcvc\b|"
                    r"security.?code|expir|nomor.?kartu|kartu.?kredit|credit.?card")
CAPTCHA_RE = r"captcha|recaptcha|hcaptcha|turnstile"
CAPTCHA_TEXT_RE = r"captcha|saya bukan robot|i'?m not a robot|i am not a robot"
# Nama/label field yang berarti password/OTP walau type-nya bukan password (field kustom).
LOGIN_FIELD_RE = (r"pass|pwd|sandi|\botp\b|one-time|\bpin\b|2fa|mfa|kode verifikasi|"
                  r"verification code")

# Saat daemon jalan sebagai root, Chromium dijalankan sebagai uid khusus tanpa
# akun/berkas ini (bukan root, bukan nobody: di sebagian lingkungan biner
# Chromium milik nobody, jadi renderer yang lolos sebagai nobody bisa menimpa biner yang nanti
# dijalankan root). Dengan uid non-root, sandbox Chromium (namespace + seccomp-bpf)
# aktif dan --no-sandbox tidak diperlukan.
DEFAULT_BROWSER_UID = 61001
PROFILE_PREFIX = "le-browser-"
# Trampolin: dijalankan Popen SETELAH fork/exec (proses baru, aman dari thread),
# memetakan ujung socketpair ke fd 3 (baca) dan fd 4 (tulis) lalu exec Chromium.
_TRAMPOLINE = ("import os,sys\n"
               "fd=int(sys.argv[1]);os.dup2(fd,3);os.dup2(fd,4);os.close(fd)\n"
               "os.execv(sys.argv[2],sys.argv[2:])\n")

# Flag Chromium, dikelompokkan dengan alasan (didokumentasikan di README):
_FLAGS_BASE = (
    "--headless=new",
    "--remote-debugging-pipe",            # DevTools hanya lewat fd 3/4; TANPA port TCP
    "--no-first-run", "--no-default-browser-check", "--disable-default-apps",
    "--disable-extensions", "--disable-component-update",
    "--disable-background-networking", "--disable-sync",
    "--disable-crash-reporter", "--disable-breakpad",
    "--password-store=basic",             # jangan sentuh keyring OS
    "--window-size=1280,800",
)
_BLACKHOLE_PROXY = "--proxy-server=http://127.0.0.1:9"   # loopback otomatis di-bypass


class BrowserStartError(RuntimeError):
    pass


def _short(s: Any, n: int = _DETAIL_MAX) -> str:
    s = str(s)
    return s if len(s) <= n else s[:n] + "…"


def origin_of(url: str) -> str:
    """Origin bentuk JS location.origin: skema://host[:port], port default dibuang."""
    p = urlsplit(url)
    host = p.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = p.port
    default = {"http": 80, "https": 443}.get(p.scheme)
    return f"{p.scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def check_url(url: str, allowed_origins: Iterable[str]) -> str:
    """Validasi URL navigasi; kembalikan URL atau ValueError."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("URL wajib string 1..2048")
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url) or not url.isascii():
        raise ValueError("URL berisi spasi/karakter kontrol/non-ASCII")
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise ValueError(f"skema {p.scheme!r} ditolak (hanya http/https)")
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise ValueError("URL berisi kredensial; ditolak")
    if not p.hostname:
        raise ValueError("URL tanpa host")
    try:
        p.port
    except ValueError:
        raise ValueError("port URL tidak valid") from None
    if origin_of(url) not in set(allowed_origins):
        raise ValueError(f"origin {origin_of(url)!r} di luar allowlist")
    return url


# --------------------------------------------------------------------------
# Skrip snapshot/aksi (dijalankan di isolated world)

_JS = r"""
(function (cfg, act) {
  "use strict";
  if (act && act.deadline_ms && Date.now() > act.deadline_ms) {
    return {act: {ok: false, code: "expired", msg: "tenggat aksi lewat sebelum skrip jalan"}};
  }
  const doc = document;
  const clip = (s, n) => { s = (s == null ? "" : String(s)).replace(/\s+/g, " ").trim();
                           return s.length > n ? s.slice(0, n) + "\u2026" : s; };
  const vis = (el) => {
    if (!el || !el.isConnected || el.closest("[inert]")) return false;
    if (el.checkVisibility && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const anyVisible = (sel) => { for (const el of doc.querySelectorAll(sel)) if (vis(el)) return true; return false; };
  const SENS = new RegExp(cfg.sensitive_field_re, "i");
  const PAY = new RegExp(cfg.payment_field_re, "i");
  const CAP = new RegExp(cfg.captcha_re, "i");
  const CAPT = new RegExp(cfg.captcha_text_re, "i");
  const LOGINF = new RegExp(cfg.login_field_re, "i");
  const labelText = (el) => el.labels ? Array.from(el.labels).map(l => l.innerText).join(" ") : "";
  const ac = (el) => (el.getAttribute("autocomplete") || "");
  const fieldDesc = (el) => [el.name, el.id, ac(el), el.getAttribute("aria-label"), el.placeholder, labelText(el)].join(" ");
  const isField = (el) => el.matches("input,textarea,select");
  // Elemen yang isinya adalah NILAI ketikan pengguna: isinya tidak pernah dilaporkan.
  const valueBearing = (el) => isField(el) || el.isContentEditable ||
    /^(textbox|searchbox|combobox|spinbutton)$/.test((el.getAttribute("role") || "").split(/\s+/)[0]);
  const textSecurity = (el) => {
    try { const w = el.ownerDocument.defaultView || window;
          const v = w.getComputedStyle(el).getPropertyValue("-webkit-text-security");
          return !!v && v !== "none"; } catch (e) { return false; }
  };
  // Field berperilaku password: type=password, teks disamarkan CSS, atau nama/label password/OTP.
  const passwordLike = (el) => el.type === "password" || textSecurity(el) || LOGINF.test(fieldDesc(el));
  const sensitiveField = (el) => isField(el) && (passwordLike(el) || SENS.test(fieldDesc(el)));
  const href = location.href, origin = location.origin, path = location.pathname;
  const ready = doc.readyState;
  const body = doc.body;
  const text = body ? String(body.innerText || "").slice(0, 100000) : "";
  const ltext = text.toLowerCase();

  // Root yang diperiksa untuk sinyal sensitif: dokumen, open shadow root, dan iframe
  // same-origin yang terlihat (rekursif, dibatasi). iframe/object/embed terlihat yang
  // isinya TIDAK bisa dibaca (lintas-origin, halaman error) = buram: adapter tidak
  // bisa membuktikan tidak ada login/pembayaran di dalamnya.
  const roots = [doc], opaque = [];
  const walk = (root, depth) => {
    for (const el of root.querySelectorAll("*")) {
      if (roots.length > 60) return;
      if (el.shadowRoot && depth < 4) { roots.push(el.shadowRoot); walk(el.shadowRoot, depth + 1); }
      const tag = el.tagName;
      if (tag === "IFRAME" || tag === "FRAME" || tag === "OBJECT" || tag === "EMBED") {
        if (!vis(el)) continue;
        let d = null;
        try { d = el.contentDocument; } catch (e) { d = null; }
        if (d && d.documentElement && depth < 4) { roots.push(d); walk(d, depth + 1); }
        else if (tag !== "OBJECT" || el.getAttribute("data")) opaque.push(el);
      }
    }
  };
  walk(doc, 0);
  const qsa = (sel) => roots.flatMap(r => Array.from(r.querySelectorAll(sel)));
  const fields = qsa("input:not([type=hidden]),textarea,select").filter(vis);
  const frameText = roots.slice(1).map(r => (r.body ? String(r.body.innerText || "") : "")).join(" ").slice(0, 20000);
  const sig = {
    login: fields.some(el => passwordLike(el) ||
                          /current-password|new-password|one-time-code|username|webauthn/i.test(ac(el))),
    payment: fields.some(el => /(^|\s)cc-/i.test(ac(el)) || PAY.test(fieldDesc(el))),
    captcha: qsa(".g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey]").length > 0 ||
             qsa("iframe").some(f => CAP.test((f.getAttribute("src") || "") + " " + (f.title || ""))) ||
             qsa("[id*=captcha i],[class*=captcha i],[name*=captcha i]").length > 0 ||
             CAPT.test(text) || CAPT.test(frameText),
    opaque_frames: opaque.length,
    shadow_roots: roots.filter(r => r !== doc && r.nodeType === 11).length,
    frames: roots.filter(r => r !== doc && r.nodeType === 9).length,
  };
  const dialogs = Array.from(doc.querySelectorAll("[role=dialog],[role=alertdialog],dialog[open],[aria-modal=true]")).filter(vis);

  const matches = [], errors = [];
  for (const r of cfg.rules) {
    try {
      let ok = true;
      if (r.url != null) ok = new RegExp(r.url).test(path);
      if (ok && r.selector != null) ok = anyVisible(r.selector);
      if (ok && r.text != null) ok = ltext.includes(String(r.text).toLowerCase());
      if (ok && r.absent != null) ok = !anyVisible(r.absent);
      if (ok) matches.push(r);
    } catch (e) { errors.push(r.state + ": " + clip(e && e.message, 80)); }
  }
  const uniq = (xs) => Array.from(new Set(xs));
  const classify = () => {
    if (href === "about:blank") return {state: cfg.blank_state, conf: 1, reason: "about:blank"};
    if (!cfg.allowed_origins.includes(origin))
      return {state: "unknown", conf: 0, code: "origin_not_allowed", reason: "origin " + origin + " di luar allowlist"};
    if (sig.captcha) return {state: "captcha_required", conf: 1, reason: "penanda CAPTCHA terdeteksi"};
    if (sig.payment) return {state: "payment_required", conf: 1, reason: "field pembayaran/kartu terlihat"};
    if (sig.login) return {state: "login_required", conf: 1, reason: "field password/login terlihat"};
    if (opaque.length) return {state: "unknown", conf: 0, code: "opaque_frame",
                               reason: opaque.length + " frame terlihat yang isinya tidak bisa diperiksa (lintas-origin/error)"};
    if (errors.length) return {state: "unknown", conf: 0, code: "rule_error", reason: "state_rule gagal: " + errors.join("; ")};
    const ov = uniq(matches.filter(m => m.overlay).map(m => m.state));
    const pick = (st, xs) => {
      let c = Math.min.apply(null, xs.filter(m => m.state === st).map(m => m.confidence));
      if (ready === "loading") c = Math.min(c, 0.6);
      return c;
    };
    if (ov.length > 1) return {state: "unknown", conf: 0, code: "ambiguous", reason: "ambigu: overlay " + ov.join(",")};
    if (ov.length === 1) return {state: ov[0], conf: pick(ov[0], matches), reason: "rule overlay"};
    if (dialogs.length) return {state: cfg.dom_dialog_state, conf: 1, reason: "dialog DOM terlihat tanpa rule"};
    const pg = uniq(matches.filter(m => !m.overlay).map(m => m.state));
    if (pg.length > 1) return {state: "unknown", conf: 0, code: "ambiguous", reason: "ambigu: " + pg.join(",")};
    if (pg.length === 0) return {state: "unknown", conf: 0, code: "no_rule", reason: "tidak ada state_rule yang cocok"};
    return {state: pg[0], conf: pick(pg[0], matches), reason: "rule"};
  };
  const cls = classify();

  const IMPLICIT = {A: "link", BUTTON: "button", SELECT: "combobox", TEXTAREA: "textbox", SUMMARY: "button"};
  const roleOf = (el) => {
    const r = el.getAttribute("role");
    if (r) return r.split(/\s+/)[0];
    if (el.tagName === "INPUT") {
      const t = (el.type || "text").toLowerCase();
      if (["button", "submit", "reset", "image"].includes(t)) return "button";
      if (t === "checkbox" || t === "radio") return t;
      if (t === "search") return "searchbox";
      return "textbox";
    }
    return IMPLICIT[el.tagName] || "generic";
  };
  const nameOf = (el) => {
    const al = el.getAttribute("aria-label");
    if (al) return al;
    const lb = el.getAttribute("aria-labelledby");
    if (lb) { const t = lb.split(/\s+/).map(id => { const x = doc.getElementById(id); return x ? x.innerText : ""; }).join(" "); if (t.trim()) return t; }
    if (isField(el)) {
      const t = labelText(el); if (t.trim()) return t;
      if (el.type === "button" || el.type === "submit" || el.type === "reset") return el.value || "";
      return el.placeholder || el.title || "";
    }
    if (valueBearing(el)) return el.getAttribute("aria-placeholder") || el.title || "";
    return el.alt || el.title || el.innerText || "";
  };
  const stableSelector = (el) => {
    const uniqSel = (s) => { try { return doc.querySelectorAll(s).length === 1 ? s : null; } catch (e) { return null; } };
    if (el.id) { const s = uniqSel("#" + CSS.escape(el.id)); if (s) return s; }
    const tid = el.getAttribute("data-testid");
    if (tid) { const s = uniqSel("[data-testid=\"" + CSS.escape(tid) + "\"]"); if (s) return s; }
    const nm = el.getAttribute("name");
    if (nm) { const s = uniqSel(el.tagName.toLowerCase() + "[name=\"" + CSS.escape(nm) + "\"]"); if (s) return s; }
    return null;
  };
  const enabled = (el) => !el.matches(":disabled") && el.getAttribute("aria-disabled") !== "true";
  const INTER = "a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link]," +
                "[role=checkbox],[role=radio],[role=tab],[role=menuitem],[role=switch],[role=option],[onclick]," +
                "[contenteditable=''],[contenteditable=true],[tabindex]:not([tabindex='-1'])";
  const els = [];
  let total = 0;
  for (const el of doc.querySelectorAll(INTER)) {
    if (!vis(el)) continue;
    total++;
    if (els.length >= cfg.max_elements) continue;
    const e = {tag: el.tagName.toLowerCase(), role: roleOf(el), name: clip(nameOf(el), 80),
               selector: stableSelector(el), enabled: enabled(el)};
    if (isField(el)) e.type = String(el.type || "").toLowerCase();
    else if (valueBearing(el)) e.type = el.isContentEditable ? "contenteditable" : roleOf(el);
    else e.text = clip(el.innerText, 80);
    if (sensitiveField(el)) e.sensitive = true;
    if (dialogs.some(d => d.contains(el))) e.in_dialog = true;
    els.push(e);
  }
  const headings = Array.from(doc.querySelectorAll("h1,h2")).filter(vis).slice(0, 3).map(h => clip(h.innerText, 80));
  const snap = {href: href, origin: origin, path: path, title: clip(doc.title, 120), ready: ready,
                state: cls.state, conf: cls.conf, code: cls.code || null, reason: cls.reason,
                matched: uniq(matches.map(m => m.state)), signals: sig, dialogs: dialogs.length,
                elements: els, elements_total: total, headings: headings};
  if (!act) return {snap: snap};

  const rej = (code, msg) => ({act: {ok: false, code: code, msg: msg}, snap: snap});
  if (cls.state === "unknown" || cfg.sensitive_states.includes(cls.state))
    return rej("state_not_actionable", "state " + cls.state + " tidak boleh diberi aksi (" + cls.reason + ")");
  if (act.rule_state && cls.state !== act.rule_state)
    return rej("state_changed", "state sekarang " + cls.state + ", keputusan kernel atas " + act.rule_state);
  if (act.kind === "check") return {act: {ok: true, code: "checked"}, snap: snap};
  let found;
  try { found = doc.querySelectorAll(act.selector); } catch (e) { return rej("bad_selector", clip(e && e.message, 80)); }
  if (found.length === 0) return rej("element_missing", "elemen " + act.selector + " tidak ada");
  if (found.length > 1) return rej("element_ambiguous", "elemen " + act.selector + " cocok " + found.length + "x");
  const el = found[0];
  if (!vis(el)) return rej("element_hidden", "elemen " + act.selector + " tidak terlihat");
  if (!enabled(el)) return rej("element_disabled", "elemen " + act.selector + " disabled");
  if (dialogs.length && !dialogs.some(d => d.contains(el)))
    return rej("dialog_blocks", "dialog terbuka dan elemen di luar dialog");
  let r = el.getBoundingClientRect();
  if (r.top + r.height / 2 < 0 || r.left + r.width / 2 < 0 ||
      r.top + r.height / 2 > innerHeight || r.left + r.width / 2 > innerWidth) {
    el.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
    r = el.getBoundingClientRect();
  }
  const hit = doc.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  if (!hit || (hit !== el && !el.contains(hit)))
    return rej("element_covered", "elemen tertutup oleh " + (hit ? hit.tagName.toLowerCase() + (hit.id ? "#" + hit.id : "") : "tidak ada"));
  if (act.kind === "type") {
    const t = el.tagName === "TEXTAREA" ? "textarea" : (el.tagName === "INPUT" ? String(el.type || "text").toLowerCase() : null);
    if (!["text", "search", "url", "number", "textarea"].includes(t)) return rej("not_text_field", "bukan field teks (" + t + ")");
    if (el.readOnly) return rej("readonly", "field readonly");
    if (sensitiveField(el)) return rej("sensitive_field", "field sensitif; ketik ditolak");
    el.focus();
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, act.text);
    el.dispatchEvent(new Event("input", {bubbles: true}));
    el.dispatchEvent(new Event("change", {bubbles: true}));
    return {act: {ok: true, code: "typed"}, snap: snap};
  }
  if (act.kind === "click") { el.click(); return {act: {ok: true, code: "clicked"}, snap: snap}; }
  return rej("bad_kind", "kind tidak dikenal");
})
"""


# --------------------------------------------------------------------------
# Proses Chromium

def processes_mentioning(token: str) -> list[int]:
    """PID proses hidup yang cmdline-nya memuat token.

    Proses ini dan leluhurnya dikecualikan: shell/CI yang menjalankan test
    bisa memuat token yang sama di baris perintahnya (mis. perintah grep
    untuk memeriksa sisa proses) tanpa menjadi Chromium yatim.
    """
    out, me = [], os.getpid()
    excluded = {me}
    pid = me
    for _ in range(64):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                ppid = int(f.read().decode(errors="replace").rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
        if ppid <= 1 or ppid in excluded:
            break
        excluded.add(ppid)
        pid = ppid
    tok = token.encode()
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) in excluded:
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                if tok in f.read():
                    out.append(int(d))
        except OSError:
            continue
    return out


def _proc_start_time(pid: int) -> str | None:
    """Field starttime /proc/<pid>/stat (melindungi dari pid yang dipakai ulang)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode(errors="replace")
        return data.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _check_browser_uid(uid: int, chrome_path: str) -> None:
    """uid Chromium wajib bukan root dan tidak memiliki biner/direktori Chromium."""
    if isinstance(uid, bool) or not isinstance(uid, int) or not 0 < uid < 2 ** 31:
        raise BrowserStartError(f"browser_uid tidak valid: {uid!r}")
    if uid == 65534:
        raise BrowserStartError("browser_uid 65534 (nobody) ditolak: uid bersama, dan di lingkungan pengembangan "
                                "pemilik biner Chromium di sebagian lingkungan")
    p = Path(chrome_path)
    for q in (p, *p.parents):
        try:
            if q.stat().st_uid == uid:
                raise BrowserStartError(f"browser_uid {uid} memiliki {q}; renderer yang lolos bisa "
                                        "menimpa biner yang dijalankan root. Pakai uid khusus.")
        except OSError:
            continue


def sweep_stale_profiles(tmp_root: str | None = None) -> list[str]:
    """Hapus direktori profil le-browser-* milik euid ini yang pemiliknya (pid+starttime
    di owner.json) sudah mati dan tidak ada proses yang menyebutnya. Dipanggil daemon
    saat start: membersihkan sisa setelah daemon di-SIGKILL. Direktori tanpa owner.json
    hanya dihapus bila berumur > 1 jam. Kembalikan path yang dihapus."""
    root = Path(tmp_root or tempfile.gettempdir())
    removed = []
    try:
        cands = [p for p in root.iterdir() if p.name.startswith(PROFILE_PREFIX)]
    except OSError:
        return removed
    me = os.geteuid()
    for d in cands:
        try:
            st = d.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != me:
                continue
            owner = d / "owner.json"
            try:
                ost = owner.lstat()
                if not stat.S_ISREG(ost.st_mode) or ost.st_uid != me:
                    continue
                info = json.loads(owner.read_text())
                pid, start = int(info["pid"]), info["start"]
                now = _proc_start_time(pid)
                if now is not None and (start is None or now == str(start)):
                    continue                     # pemilik (mungkin) masih hidup
            except FileNotFoundError:
                if time.time() - st.st_mtime < 3600:
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if processes_mentioning(str(d)):
                continue
            shutil.rmtree(d, ignore_errors=True)
            if not d.exists():
                removed.append(str(d))
        except OSError:
            continue
    return removed


class ChromiumProcess:
    """Chromium headless dengan profil sementara terisolasi, DevTools lewat pipa.

    Tata letak direktori (euid 0, Chromium sebagai browser_uid):
        le-browser-XXXX/      milik euid, 0711 (uid browser hanya bisa menembus)
          owner.json          pid+starttime pemilik (untuk sweep_stale_profiles)
          chrome.log          stdout/stderr Chromium (fd diwariskan; uid browser tidak
                              bisa menggantinya dengan symlink)
          webgl-policy        kebijakan kosong, 0644, dipatok sha256 di flag
          data/               milik uid browser, 0700: profile/ home/ cache/ tmp/
    Tanpa root: semua milik euid sendiri, direktori luar 0700.
    """

    def __init__(self, chrome_path: str = DEFAULT_CHROME, *, no_sandbox: bool = False,
                 browser_uid: int | None = None, block_external_network: bool = True,
                 start_timeout_s: float = 20.0, loopback_origins: Iterable[str] = ()):
        if not (os.path.isabs(chrome_path) and os.path.isfile(chrome_path)
                and os.access(chrome_path, os.X_OK)):
            raise BrowserStartError(f"Chromium tidak ditemukan/executable: {chrome_path!r}")
        self.chrome_path = chrome_path
        self.no_sandbox = bool(no_sandbox)
        if os.geteuid() == 0:
            self.run_uid: int | None = DEFAULT_BROWSER_UID if browser_uid is None else browser_uid
            _check_browser_uid(self.run_uid, chrome_path)
        else:
            if browser_uid is not None and browser_uid != os.geteuid():
                raise BrowserStartError("browser_uid hanya bisa diganti saat daemon root")
            self.run_uid = None
        self.block_external_network = block_external_network
        # Build ini menerapkan Local Network Access pada navigasi top-level: loopback
        # ditolak (ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS) bahkan dari about:blank.
        # Hanya host:port origin allowlist yang ditandai address space "public";
        # port loopback lain tetap terlindungi LNA (juga dari halaman fixture).
        self.space_overrides = []
        for o in loopback_origins:
            p = urlsplit(o)
            port = p.port or {"http": 80, "https": 443}[p.scheme]
            hosts = ["127.0.0.1", "[::1]"] if p.hostname == "localhost" else \
                [f"[{p.hostname}]" if ":" in (p.hostname or "") else p.hostname]
            self.space_overrides += [f"{h}:{port}=public" for h in hosts]
        self.start_timeout_s = float(start_timeout_s)
        self.tmpdir: str | None = None
        self.proc: subprocess.Popen | None = None
        self.sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._killed = False

    @property
    def data_dir(self) -> Path:
        assert self.tmpdir is not None
        return Path(self.tmpdir, "data")

    def flags(self) -> list[str]:
        assert self.tmpdir is not None
        pol = Path(self.tmpdir, "webgl-policy")
        f = [*_FLAGS_BASE, f"--user-data-dir={self.data_dir / 'profile'}",
             f"--disk-cache-dir={self.data_dir / 'cache'}",
             f"--hatch-webgl-allowed-domains-file={pol}",
             f"--hatch-webgl-allowed-domains-sha256={hashlib.sha256(_WEBGL_POLICY).hexdigest()}"]
        if self.space_overrides:
            f.append("--ip-address-space-overrides=" + ",".join(self.space_overrides))
        if self.block_external_network:
            f.append(_BLACKHOLE_PROXY)
        if self.no_sandbox:
            f.append("--no-sandbox")
        return f

    def _prepare_dirs(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
        uid = self.run_uid
        os.chmod(self.tmpdir, 0o711 if uid is not None else 0o700)
        Path(self.tmpdir, "owner.json").write_text(json.dumps(
            {"pid": os.getpid(), "start": _proc_start_time(os.getpid())}))
        pol = Path(self.tmpdir, "webgl-policy")
        pol.write_bytes(_WEBGL_POLICY)
        os.chmod(pol, 0o644)
        os.mkdir(self.data_dir, 0o700)
        for sub in ("profile", "home", "cache", "tmp"):
            os.mkdir(self.data_dir / sub, 0o700)
        if uid is not None:
            self._seed_font_cache()
            try:
                for d in (self.data_dir, *(self.data_dir / s for s in
                                           ("profile", "home", "cache", "tmp"))):
                    os.chown(d, uid, uid)
                fc = self.data_dir / "cache" / "fontconfig"
                if fc.is_dir():
                    for f in (fc, *fc.iterdir()):
                        os.chown(f, uid, uid)
            except OSError as e:
                raise BrowserStartError(f"tidak bisa menyerahkan profil ke uid {uid}: "
                                        f"{type(e).__name__} (uid tidak termap?)") from None

    def _seed_font_cache(self) -> None:
        """Salin cache fontconfig sistem (sering 0660 root, tidak terbaca uid browser)
        ke cache milik run ini. Tanpa ini fontconfig membangun ulang ~3,6 MB cache di
        setiap start (+~1,4 s diukur). Salinan per run: tidak ada state lintas run dan
        berkas sistem tidak diubah. Cache yang basi/rusak hanya dibangun ulang fontconfig."""
        src = Path("/var/cache/fontconfig")
        dst = self.data_dir / "cache" / "fontconfig"
        try:
            files = [f for f in src.iterdir() if ".cache-" in f.name]
        except OSError:
            return
        for f in files[:64]:
            try:
                st = f.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_size > 64 << 20:
                    continue
                dst.mkdir(mode=0o700, exist_ok=True)
                shutil.copyfile(f, dst / f.name, follow_symlinks=False)
            except OSError:
                continue

    def start(self) -> socket.socket:
        """Jalankan Chromium; kembalikan ujung induk socketpair DevTools."""
        self._prepare_dirs()
        data = self.data_dir
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(data / "home"),
               "XDG_CONFIG_HOME": str(data / "home" / ".config"),
               "XDG_CACHE_HOME": str(data / "cache"), "TMPDIR": str(data / "tmp")}
        python = sys.executable or "/usr/bin/python3"
        log = open(Path(self.tmpdir, "chrome.log"), "wb")
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        cfd = -1
        try:
            # fd >= 10 agar dup2 ke 3/4 di trampolin tidak menimpa dirinya sendiri.
            cfd = fcntl.fcntl(child.fileno(), fcntl.F_DUPFD_CLOEXEC, 10)
            child.close()
            ids = {} if self.run_uid is None else \
                {"user": self.run_uid, "group": self.run_uid, "extra_groups": []}
            with self._lock:
                if self._killed:
                    raise BrowserStartError("ditutup sebelum start")
                self.sock = parent
                self.proc = subprocess.Popen(
                    [python, "-I", "-S", "-c", _TRAMPOLINE, str(cfd), self.chrome_path,
                     *self.flags(), "about:blank"],
                    pass_fds=(cfd,), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    env=env, close_fds=True, start_new_session=True, cwd=str(data), **ids)
        except OSError as e:
            parent.close()
            self.kill()
            raise BrowserStartError(f"gagal menjalankan Chromium: {type(e).__name__}") from None
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
            if cfd >= 0:
                os.close(cfd)
            log.close()
        return parent

    def log_tail(self, n: int = 600) -> str:
        try:
            fd = os.open(Path(self.tmpdir, "chrome.log"), os.O_RDONLY | os.O_NOFOLLOW)
        except (OSError, TypeError):
            return ""
        try:
            size = os.fstat(fd).st_size
            data = os.pread(fd, 4000, max(0, size - 4000)).decode(errors="replace")
        except OSError:
            return ""
        finally:
            os.close(fd)
        keep = [ln for ln in data.splitlines() if "dbus" not in ln.lower()]
        return _short(" | ".join(keep[-4:]), n)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def kill(self) -> None:
        """Idempoten: tutup pipa, bunuh grup proses + sisa yang menyebut tmpdir, hapus tmpdir."""
        with self._lock:
            self._killed = True
            s, self.sock = self.sock, None
            if s is not None:
                try:
                    s.close()      # Chromium membaca EOF dan keluar sendiri
                except OSError:
                    pass
            p = self.proc
            if p is not None and p.returncode is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)   # sesi baru: pgid == pid
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
            if self.tmpdir:
                for _ in range(50):
                    pids = processes_mentioning(self.tmpdir)
                    if not pids:
                        break
                    for pid in pids:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    time.sleep(0.02)
                for _ in range(20):
                    shutil.rmtree(self.tmpdir, ignore_errors=True)
                    if not os.path.exists(self.tmpdir):
                        break
                    time.sleep(0.05)


# --------------------------------------------------------------------------
# Adapter

_INTERRUPTS = ("Page.javascriptDialogOpening", "Inspector.targetCrashed", "Inspector.detached",
               "Target.detachedFromTarget", "Target.targetCrashed")


class _Fail(Exception):
    def __init__(self, code: str, msg: str, sent: bool = False, extra: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.sent, self.extra = code, msg, sent, extra or {}


class BrowserAdapter:
    """Lihat docstring modul.

    base_url     : URL awal (loopback kecuali allow_remote). Dasar URL relatif aksi navigate.
    state_rules  : list {"state", "url"? (regex path), "selector"? (CSS, wajib ada yang
                   terlihat), "text"? (substring teks terlihat, tanpa beda huruf),
                   "absent"? (CSS, wajib tidak terlihat), "overlay"? (bool, menang atas
                   rule halaman), "confidence"? (0,1], default 1.0), "note"?}.
                   Minimal satu dari url/selector/text.
    actions      : {nama: {"kind": "click", "selector"} | {"kind": "type", "selector", "text"}
                   | {"kind": "navigate", "url"} | {"kind": "dialog", "accept"?: bool,
                   "message_contains"?: str}} = capabilities.
    allowed_origins : origin yang boleh dibuka/diberi aksi (default: origin base_url).
    timeout_s    : batas waktu nyata total per observe/act.
    autostart    : False = panggil start() sendiri (daemon: setelah lease didapat).
    """

    def __init__(self, base_url: str, *, state_rules: list[Mapping[str, Any]],
                 actions: Mapping[str, Mapping[str, Any]],
                 allowed_actions: Iterable[str] | None = None,
                 allowed_origins: Iterable[str] | None = None,
                 chrome_path: str = DEFAULT_CHROME, timeout_s: float = 1.0,
                 start_timeout_s: float = 20.0, clock: Clock | None = None,
                 allow_remote: bool = False, no_sandbox: bool = False,
                 browser_uid: int | None = None,
                 blank_state: str = "blank", dialog_state: str = "js_dialog",
                 dom_dialog_state: str = "dialog_open", max_elements: int = 30,
                 require_rule_state: bool = True, autostart: bool = True):
        if not (isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool)
                and math.isfinite(timeout_s) and timeout_s > 0):
            raise ValueError("timeout_s wajib angka > 0")
        p = urlsplit(base_url) if isinstance(base_url, str) else None
        if p is None or p.scheme not in ("http", "https") or not p.hostname:
            raise ValueError("base_url wajib http(s)://host[:port]/...")
        if p.username is not None or p.password is not None or p.query or p.fragment:
            raise ValueError("base_url tidak boleh berisi kredensial/query/fragment")
        self.no_sandbox = bool(no_sandbox)
        origins = [origin_of(base_url)] if allowed_origins is None else list(allowed_origins)
        for o in origins:
            if not isinstance(o, str) or origin_of(o) != o or urlsplit(o).scheme not in ("http", "https"):
                raise ValueError(f"origin tidak valid (bentuk skema://host[:port]): {o!r}")
            if not allow_remote and not _is_loopback(urlsplit(o).hostname or ""):
                raise ValueError(f"origin {o!r} bukan loopback; perlu allow_remote=True")
        if allow_remote and self.no_sandbox:
            raise ValueError("allow_remote ditolak saat Chromium tanpa sandbox (root): "
                             "hanya fixture loopback terisolasi yang boleh dibuka tanpa sandbox")
        self.allowed_origins = tuple(dict.fromkeys(origins))
        self.base_url = check_url(base_url, self.allowed_origins)
        for st in (blank_state, dialog_state, dom_dialog_state):
            if not _NAME_RE.match(st) or st == UNKNOWN:
                raise ValueError(f"nama state tidak valid: {st!r}")
        self.blank_state, self.dialog_state, self.dom_dialog_state = \
            blank_state, dialog_state, dom_dialog_state
        self._rules = [self._check_rule(i, r) for i, r in enumerate(state_rules)]
        if not self._rules:
            raise ValueError("state_rules tidak boleh kosong")
        self._actions = {n: self._check_action(n, s) for n, s in actions.items()}
        self._caps = frozenset(self._actions)
        allowed = self._caps if allowed_actions is None else frozenset(allowed_actions)
        if not allowed <= self._caps:
            raise ValueError(f"allowed_actions di luar actions: {sorted(allowed - self._caps)}")
        self.allowed = allowed
        self.timeout_s = float(timeout_s)
        self.require_rule_state = bool(require_rule_state)
        self.clock: Clock = clock or RealClock()
        self._cfg = json.dumps({
            "rules": self._rules, "allowed_origins": list(self.allowed_origins),
            "blank_state": blank_state, "dom_dialog_state": dom_dialog_state,
            "max_elements": int(max_elements), "sensitive_states": list(SENSITIVE_DETECTED),
            "sensitive_field_re": SENSITIVE_FIELD_RE, "payment_field_re": PAYMENT_FIELD_RE,
            "captcha_re": CAPTCHA_RE, "captcha_text_re": CAPTCHA_TEXT_RE,
            "login_field_re": LOGIN_FIELD_RE,
        }, ensure_ascii=True)
        self._chrome = ChromiumProcess(
            chrome_path, no_sandbox=self.no_sandbox, browser_uid=browser_uid,
            start_timeout_s=start_timeout_s,
            loopback_origins=[o for o in self.allowed_origins
                              if _is_loopback(urlsplit(o).hostname or "")])
        self._lock = threading.Lock()          # satu operasi CDP sekaligus
        self._closed = threading.Event()
        self._started = False
        self._cdp: CDPSession | None = None
        self._target_id: str | None = None
        self._world: tuple[str, str, int] | None = None   # (frameId, loaderId, contextId)
        # Main frame dilacak dari event Page.frameNavigated: Page.getFrameTree tertahan
        # selama ada navigasi tertunda (server lambat), jadi hanya dipanggil saat start.
        self._frame: dict[str, str] = {}
        # Navigasi lintas-dokumen yang belum commit: Chromium menahan pesan DevTools ke
        # renderer sampai commit, jadi evaluate akan tertahan. Dilacak dari event.
        self._nav_since: float | None = None
        self._dialog: dict | None = None
        self._crashed = False
        self._detached: str | None = None
        self._seq = 0
        self._watermark = -math.inf
        self.stats = {"acts_sent": 0, "acts_rejected": 0, "observe_errors": 0}
        if autostart:
            self.start()

    # ---------------- validasi konfigurasi

    def _check_rule(self, i: int, r: Mapping[str, Any]) -> dict:
        where = f"state_rules[{i}]"
        if not isinstance(r, Mapping):
            raise ValueError(f"{where}: wajib objek")
        extra = set(r) - _RULE_KEYS
        if extra:
            raise ValueError(f"{where}: kunci tidak dikenal {sorted(extra)}")
        st = r.get("state")
        if not isinstance(st, str) or not _NAME_RE.match(st) or st == UNKNOWN:
            raise ValueError(f"{where}: state tidak valid {st!r}")
        if not any(k in r for k in ("url", "selector", "text")):
            raise ValueError(f"{where}: minimal satu dari url/selector/text")
        out: dict[str, Any] = {"state": st, "url": None, "selector": None, "text": None,
                               "absent": None, "overlay": bool(r.get("overlay", False)),
                               "confidence": 1.0}
        for k in ("url", "selector", "text", "absent"):
            if k in r:
                v = r[k]
                if not isinstance(v, str) or not v or len(v) > 300 or "\0" in v:
                    raise ValueError(f"{where}: {k} wajib string 1..300")
                out[k] = v
        if out["url"] is not None:
            try:
                re.compile(out["url"])
            except re.error as e:
                raise ValueError(f"{where}: url regex tidak valid: {e}") from None
        if "overlay" in r and not isinstance(r["overlay"], bool):
            raise ValueError(f"{where}: overlay wajib bool")
        if "confidence" in r:
            c = r["confidence"]
            if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 < c <= 1:
                raise ValueError(f"{where}: confidence wajib di (0, 1]")
            out["confidence"] = float(c)
        return out

    def _check_action(self, name: str, s: Mapping[str, Any]) -> dict:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ValueError(f"nama aksi tidak valid: {name!r}")
        if not isinstance(s, Mapping) or s.get("kind") not in _ACTION_KEYS:
            raise ValueError(f"aksi {name!r}: kind wajib salah satu {sorted(_ACTION_KEYS)}")
        kind = s["kind"]
        extra = set(s) - _ACTION_KEYS[kind] - {"kind"}
        if extra:
            raise ValueError(f"aksi {name!r}: kunci tidak dikenal {sorted(extra)}")
        out: dict[str, Any] = {"kind": kind}
        if kind in ("click", "type"):
            sel = s.get("selector")
            if not isinstance(sel, str) or not sel or len(sel) > 300 or "\0" in sel:
                raise ValueError(f"aksi {name!r}: selector wajib string 1..300")
            out["selector"] = sel
        if kind == "type":
            t = s.get("text")
            if not isinstance(t, str) or not 0 < len(t) <= 200 or not t.isprintable():
                raise ValueError(f"aksi {name!r}: text wajib string tercetak 1..200")
            out["text"] = t
        if kind == "navigate":
            u = s.get("url")
            if not isinstance(u, str):
                raise ValueError(f"aksi {name!r}: url wajib string")
            try:
                out["url"] = check_url(urljoin(self.base_url, u), self.allowed_origins)
            except ValueError as e:
                raise ValueError(f"aksi {name!r}: {e}") from None
        if kind == "dialog":
            acc = s.get("accept", False)
            mc = s.get("message_contains")
            if not isinstance(acc, bool):
                raise ValueError(f"aksi {name!r}: accept wajib bool")
            if mc is not None and (not isinstance(mc, str) or not mc or len(mc) > 200):
                raise ValueError(f"aksi {name!r}: message_contains wajib string 1..200")
            if acc and mc is None:
                # Menerima confirm() = menjawab "ya" atas pertanyaan halaman. Tanpa teks
                # yang disyaratkan, itu persetujuan buta atas pilihan apa pun.
                raise ValueError(f"aksi {name!r}: accept=true wajib message_contains")
            out.update(accept=acc, message_contains=mc)
        return out

    # ---------------- siklus hidup

    def start(self) -> "BrowserAdapter":
        """Jalankan Chromium dan sambungkan CDP. Gagal -> BrowserStartError (proses dibersihkan)."""
        with self._lock:
            if self._started:
                return self
            if self._closed.is_set():
                raise BrowserStartError("adapter sudah ditutup")
            self._started = True
            try:
                sock = self._chrome.start()
                deadline = time.monotonic() + self._chrome.start_timeout_s
                self._cdp = CDPSession(PipeTransport(sock), on_event=self._on_event)
                self._attach_page(deadline)
                # Unduhan ditolak di tingkat browser; gagal = start gagal (fail closed).
                self._cdp.call("Browser.setDownloadBehavior", {"behavior": "deny"},
                               deadline=deadline, browser=True)
                self._cdp.call("Page.enable", deadline=deadline)
                self._cdp.call("Inspector.enable", deadline=deadline)
                fr = (self._cdp.call("Page.getFrameTree", deadline=deadline)
                      .get("frameTree") or {}).get("frame") or {}
                if not self._frame:
                    self._set_frame(fr)
            except (BrowserStartError, TransportError, CDPError, TimeoutError, OSError) as e:
                tail = self._chrome.log_tail() if not self._chrome.alive() else ""
                self._teardown()
                if isinstance(e, BrowserStartError):
                    raise
                raise BrowserStartError(f"gagal menyambung CDP: {type(e).__name__}: {_short(e)}"
                                        + (f" | log: {tail}" if tail else "")) from None
            if self._closed.is_set():   # close() datang saat start
                self._teardown()
                raise BrowserStartError("adapter ditutup saat start")
        return self

    def _attach_page(self, deadline: float) -> None:
        """Tunggu target halaman awal (about:blank) lalu attach sesi flatten."""
        while True:
            infos = self._cdp.call("Target.getTargets", deadline=deadline,
                                   browser=True).get("targetInfos") or []
            pages = [t for t in infos if isinstance(t, dict) and t.get("type") == "page"]
            if len(pages) == 1:
                break
            if len(pages) > 1:
                raise BrowserStartError(f"{len(pages)} target halaman saat start; diharapkan 1")
            time.sleep(0.02)
            if time.monotonic() >= deadline:
                raise BrowserStartError("target halaman tidak muncul")
        self._target_id = str(pages[0].get("targetId", ""))
        sid = self._cdp.call("Target.attachToTarget", {"targetId": self._target_id,
                                                        "flatten": True},
                             deadline=deadline, browser=True).get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise BrowserStartError("attachToTarget tanpa sessionId")
        self._cdp.session_id = sid

    def capabilities(self) -> frozenset[str]:
        return self._caps

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def chromium(self) -> ChromiumProcess:
        return self._chrome

    def close(self) -> None:
        """Idempoten, aman dari thread lain: putus CDP, bunuh grup proses, hapus profil."""
        self._closed.set()
        self._teardown()

    def _teardown(self) -> None:
        cdp = self._cdp
        if cdp is not None:
            cdp.close()
        self._chrome.kill()

    def __enter__(self) -> "BrowserAdapter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------- event CDP

    def _on_event(self, method: str, params: dict) -> None:
        if method == "Page.javascriptDialogOpening":
            self._dialog = {"type": str(params.get("type", "")),
                            "message": str(params.get("message", ""))[:2000]}
        elif method == "Page.javascriptDialogClosed":
            self._dialog = None
        elif method == "Inspector.targetCrashed":
            self._crashed = True
        elif method == "Inspector.detached":
            self._detached = str(params.get("reason", "detached"))
        elif method == "Target.detachedFromTarget":
            if self._cdp is not None and params.get("sessionId") == self._cdp.session_id:
                self._detached = "target dilepas browser"
        elif method in ("Target.targetCrashed", "Target.targetDestroyed"):
            if params.get("targetId") == self._target_id:
                if method == "Target.targetCrashed":
                    self._crashed = True
                else:
                    self._detached = "target halaman dihancurkan"
        elif method == "Page.frameStartedNavigating":
            if params.get("frameId") == self._frame.get("id") \
                    and params.get("navigationType") not in ("sameDocument",):
                self._nav_since = time.monotonic()
        elif method == "Page.frameNavigated":
            fr = params.get("frame") or {}
            if not fr.get("parentId"):
                self._set_frame(fr)
                self._nav_since = None
        elif method == "Page.navigatedWithinDocument":
            if params.get("frameId") == self._frame.get("id"):
                self._frame["url"] = str(params.get("url", ""))
                self._nav_since = None
        elif method == "Page.frameStoppedLoading":
            if params.get("frameId") == self._frame.get("id"):
                self._nav_since = None

    def _set_frame(self, fr: Mapping[str, Any]) -> None:
        self._frame = {"id": str(fr.get("id", "")), "loader": str(fr.get("loaderId", "")),
                       "url": str(fr.get("url", "")),
                       "unreachable": str(fr.get("unreachableUrl", "") or "")}

    # ---------------- observe

    def observe(self) -> Observation:
        with self._lock:
            self._seq += 1
            seq = self._seq
            t0 = self.clock.now()
            try:
                self._precheck()
                deadline = time.monotonic() + self.timeout_s
                try:
                    self._cdp.drain()
                except (TimeoutError, TransportError, OSError) as e:
                    raise self._io_fail(e) from None
                if self._dialog is not None:
                    return self._dialog_obs(seq, t0)
                nav = self._nav_since
                if nav is not None and time.monotonic() - nav < NAV_PROBE_AFTER_S:
                    raise _Fail("navigating", "navigasi halaman sedang berjalan (belum commit)",
                                extra={"navigating_s": round(time.monotonic() - nav, 3)})
                try:
                    snap = self._snapshot(None, deadline)["snap"]
                except _Fail as e:
                    if nav is not None and e.code == "timeout" and self._nav_since == nav:
                        raise _Fail("navigating", "navigasi masih tertunda; probe snapshot timeout",
                                    extra={"navigating_s": round(time.monotonic() - nav, 3),
                                           "probe": "timeout"}) from None
                    raise
                if nav is not None and self._nav_since == nav:
                    self._nav_since = None   # snapshot berhasil: navigasi tidak lagi menahan
            except _Fail as e:
                self.stats["observe_errors"] += 1
                return self._unknown(seq, t0, e.code, e.msg, **e.extra)
            except CDPInterrupted:
                return self._dialog_obs(seq, t0)
            return self._snap_obs(seq, t0, snap)

    def _precheck(self) -> None:
        if self._closed.is_set():
            raise _Fail("closed", "adapter sudah ditutup")
        if not self._started or self._cdp is None:
            raise _Fail("not_started", "adapter belum start()")
        if not self._chrome.alive():
            raise _Fail("browser_exited", f"proses Chromium sudah keluar "
                                          f"(exit {self._chrome.proc.returncode})")
        if self._crashed:
            raise _Fail("target_crashed", "renderer halaman crash")
        if self._detached is not None:
            raise _Fail("detached", f"sesi CDP terlepas: {self._detached}")
        if self._cdp.closed:
            raise _Fail("connection", "koneksi CDP putus")

    def _io_fail(self, e: BaseException, sent: bool = False) -> _Fail:
        if self._closed.is_set():
            return _Fail("closed", "adapter ditutup saat operasi berjalan", sent)
        if isinstance(e, TimeoutError):
            return _Fail("timeout", f"CDP > {self.timeout_s}s (waktu nyata)", sent)
        if isinstance(e, TransportError):
            code = "browser_exited" if not self._chrome.alive() else "connection"
            return _Fail(code, f"{e.code}: {_short(e.msg)}", sent)
        if isinstance(e, CDPError):
            return _Fail("cdp_error", _short(str(e)), sent)
        return _Fail("io", f"{type(e).__name__}: {_short(e)}", sent)

    def _ensure_world(self, deadline: float) -> int:
        fr = self._frame
        if fr.get("url", "").startswith("chrome-error:") or fr.get("unreachable"):
            raise _Fail("navigation_error", "halaman error navigasi (tidak bisa dijangkau)")
        key = (fr.get("id", ""), fr.get("loader", ""))
        if self._world is not None and self._world[:2] == key:
            return self._world[2]
        try:
            res = self._cdp.call("Page.createIsolatedWorld",
                                 {"frameId": key[0], "worldName": "live_executor",
                                  "grantUniveralAccess": False}, deadline=deadline,
                                 interrupt_on=_INTERRUPTS)
        except CDPInterrupted as e:
            if e.method != "Page.javascriptDialogOpening":
                raise _Fail("target_crashed" if "rashed" in e.method else "detached",
                            f"{e.method} saat menyiapkan isolated world") from None
            raise
        except (TimeoutError, TransportError, CDPError, OSError) as e:
            raise self._io_fail(e) from None
        if self._frame.get("loader") != key[1]:
            raise _Fail("navigating", "dokumen berganti saat menyiapkan isolated world")
        ctx = res.get("executionContextId")
        if not isinstance(ctx, int):
            raise _Fail("cdp_error", "createIsolatedWorld tanpa executionContextId")
        self._world = (key[0], key[1], ctx)
        return ctx

    def _snapshot(self, act: dict | None, deadline: float) -> dict:
        """Jalankan skrip di isolated world. CDPInterrupted bila dialog JS muncul."""
        expr = f"({_JS})({self._cfg}, {json.dumps(act) if act else 'null'})"
        for attempt in (1, 2):
            ctx = self._ensure_world(deadline)
            try:
                res = self._cdp.call("Runtime.evaluate",
                                     {"expression": expr, "contextId": ctx, "returnByValue": True,
                                      "awaitPromise": False, "userGesture": False},
                                     deadline=deadline,
                                     interrupt_on=_INTERRUPTS)
            except CDPInterrupted as e:
                if e.method != "Page.javascriptDialogOpening":
                    raise _Fail("target_crashed" if "rashed" in e.method else "detached",
                                f"{e.method} saat evaluate", sent=act is not None) from None
                raise
            except CDPError as e:
                if "context" in e.message.lower() and attempt == 1:
                    self._world = None          # dokumen berganti di tengah jalan
                    if act is not None:
                        raise _Fail("context_changed", "konteks halaman berganti (navigasi) "
                                    "sebelum aksi dievaluasi") from None
                    continue
                raise self._io_fail(e, sent=act is not None) from None
            except (TimeoutError, TransportError, OSError) as e:
                raise self._io_fail(e, sent=act is not None) from None
            if "exceptionDetails" in res:
                ex = res["exceptionDetails"]
                msg = (ex.get("exception") or {}).get("description") or ex.get("text") or "?"
                raise _Fail("script_error", _short(msg), sent=act is not None)
            val = (res.get("result") or {}).get("value")
            if not isinstance(val, dict):
                raise _Fail("bad_snapshot", "hasil snapshot bukan objek", sent=act is not None)
            return val
        raise _Fail("context_changed", "konteks halaman terus berganti")

    # ---------------- pembentukan Observation

    def _stamp(self, t0: float) -> float:
        captured = max(t0, self._watermark)
        self._watermark = captured
        return captured

    def _unknown(self, seq: int, t0: float, code: str, msg: str, **extra: Any) -> Observation:
        return Observation(state=UNKNOWN, captured_at=self._stamp(t0), seq=seq, confidence=0.0,
                           facts={"error": code, **extra}, detail=_short(msg))

    def _dialog_obs(self, seq: int, t0: float) -> Observation:
        d = self._dialog or {"type": "?", "message": ""}
        facts = {"dialog": {"type": d["type"], "message": _short(d["message"], 120)}}
        if d["type"] not in ("alert", "confirm"):
            return self._unknown(seq, t0, "unsupported_dialog",
                                 f"dialog JS tipe {d['type']!r} tidak ditangani adapter", **facts)
        for st, rx in _DIALOG_SENSITIVE:
            if rx.search(d["message"]):
                return Observation(state=st, captured_at=self._stamp(t0), seq=seq,
                                   confidence=1.0, facts=facts,
                                   detail="pesan dialog JS menyiratkan aksi sensitif")
        return Observation(state=self.dialog_state, captured_at=self._stamp(t0), seq=seq,
                           confidence=1.0, facts=facts, detail=f"dialog JS {d['type']}")

    def _snap_obs(self, seq: int, t0: float, s: dict) -> Observation:
        href = str(s.get("href", ""))
        facts = self._facts(s)
        state, conf = str(s.get("state", UNKNOWN)), s.get("conf", 0)
        if href != "about:blank" and origin_of(href) not in self.allowed_origins:
            return self._unknown(seq, t0, "origin_not_allowed",
                                 f"halaman di origin {origin_of(href)!r} di luar allowlist", **facts)
        if state == UNKNOWN or not _NAME_RE.match(state):
            return self._unknown(seq, t0, str(s.get("code") or "unknown"),
                                 str(s.get("reason", "")), **facts)
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0 <= conf <= 1:
            return self._unknown(seq, t0, "bad_snapshot", "confidence tidak valid", **facts)
        return Observation(state=state, captured_at=self._stamp(t0), seq=seq,
                           confidence=float(conf), facts=facts,
                           detail=_short(s.get("reason", "")))

    def _facts(self, s: dict) -> dict:
        href = str(s.get("href", ""))
        p = urlsplit(href)
        url = href if href == "about:blank" else f"{origin_of(href)}{p.path}"
        facts = {"url": url, "has_query": bool(p.query), "title": s.get("title", ""),
                 "ready_state": s.get("ready", ""), "headings": s.get("headings", []),
                 "matched": s.get("matched", []), "signals": s.get("signals", {}),
                 "dom_dialogs": s.get("dialogs", 0), "elements": s.get("elements", []),
                 "elements_total": s.get("elements_total", 0)}
        facts = sanitize_facts(facts)
        while len(json.dumps(facts, ensure_ascii=False)) > MAX_FACTS_BYTES and facts["elements"]:
            facts["elements"] = facts["elements"][: len(facts["elements"]) // 2]
            facts["elements_truncated"] = True
        return facts

    # ---------------- act

    def act(self, action: Action) -> ActResult:
        with self._lock:
            res = self._act(action)
            self.stats["acts_sent" if res.ok else "acts_rejected"] += 1
            return res

    def _reject(self, msg: str) -> ActResult:
        return ActResult(False, self.clock.now(), f"ditolak tanpa efek: {msg}")

    def _act(self, action: Action) -> ActResult:
        name = action.name
        if name not in self.allowed:
            return self._reject(f"{name!r} di luar allowlist adapter (tidak ada panggilan CDP)")
        spec = self._actions[name]
        if self.require_rule_state and not action.rule_state:
            return self._reject("Action.rule_state kosong; prasyarat state wajib")
        try:
            self._precheck()
            deadline = time.monotonic() + self.timeout_s
            self._cdp.drain()
        except _Fail as e:
            return self._reject(f"{e.code}: {e.msg}")
        except (TimeoutError, TransportError, OSError) as e:
            f = self._io_fail(e)
            return self._reject(f"{f.code}: {f.msg}")
        if spec["kind"] == "dialog":
            return self._act_dialog(spec, action, deadline)
        if self._dialog is not None:
            return self._reject(f"dialog JS {self._dialog['type']} terbuka; {spec['kind']} tidak "
                                "dikirim (tanpa klik buta)")
        if self._nav_since is not None:
            return self._reject("navigasi halaman sedang berjalan; state belum pasti")
        if spec["kind"] == "navigate":
            return self._act_navigate(spec, action, deadline)
        req = {"kind": spec["kind"], "selector": spec["selector"], "text": spec.get("text"),
               "rule_state": action.rule_state,
               "deadline_ms": int((time.time() + self.timeout_s) * 1000)}
        try:
            out = self._snapshot(req, deadline)
        except CDPInterrupted:
            return ActResult(False, self.clock.now(),
                             "dialog JS muncul saat aksi dievaluasi; efek tidak diketahui "
                             "(skrip aksi menolak dirinya bila jalan setelah tenggat)")
        except _Fail as e:
            if e.sent:
                return ActResult(False, self.clock.now(), f"{e.code}: {e.msg}; aksi MUNGKIN "
                                 "sudah dijalankan (efek tidak diketahui)")
            return self._reject(f"{e.code}: {e.msg}")
        a = out.get("act") or {}
        if a.get("ok") is True:
            return ActResult(True, self.clock.now(), f"{spec['kind']} {spec['selector']} "
                             f"({a.get('code')})")
        return self._reject(f"{a.get('code')}: {_short(a.get('msg', ''))}")

    def _act_navigate(self, spec: dict, action: Action, deadline: float) -> ActResult:
        req = {"kind": "check", "rule_state": action.rule_state, "deadline_ms": 0}
        try:
            out = self._snapshot(req, deadline)
        except CDPInterrupted:
            return self._reject("dialog JS muncul saat cek prasyarat navigasi")
        except _Fail as e:
            return self._reject(f"cek prasyarat gagal {e.code}: {e.msg}")
        a = out.get("act") or {}
        if a.get("ok") is not True:
            return self._reject(f"{a.get('code')}: {_short(a.get('msg', ''))}")
        try:
            res = self._cdp.call("Page.navigate", {"url": spec["url"]}, deadline=deadline)
        except (TimeoutError, TransportError, CDPError, OSError) as e:
            f = self._io_fail(e, sent=True)
            return ActResult(False, self.clock.now(), f"navigasi {f.code}: {f.msg}; efek tidak "
                             "diketahui (navigasi mungkin masih berjalan)")
        if res.get("errorText"):
            return ActResult(False, self.clock.now(),
                             f"navigasi gagal: {_short(res['errorText'], 80)} (halaman error)")
        return ActResult(True, self.clock.now(), f"navigate {origin_of(spec['url'])}"
                         f"{urlsplit(spec['url']).path}")

    def _act_dialog(self, spec: dict, action: Action, deadline: float) -> ActResult:
        d = self._dialog
        if d is None:
            return self._reject("tidak ada dialog JS terbuka")
        if action.rule_state and action.rule_state != self.dialog_state:
            return self._reject(f"rule_state {action.rule_state!r} bukan {self.dialog_state!r}")
        if d["type"] not in ("alert", "confirm"):
            return self._reject(f"dialog tipe {d['type']!r} tidak ditangani")
        if any(rx.search(d["message"]) for _, rx in _DIALOG_SENSITIVE):
            return self._reject("pesan dialog sensitif; wajib supervisor")
        if spec["message_contains"] and spec["message_contains"] not in d["message"]:
            return self._reject("pesan dialog tidak memuat teks yang disyaratkan")
        try:
            self._cdp.call("Page.handleJavaScriptDialog", {"accept": spec["accept"]},
                           deadline=deadline)
        except (TimeoutError, TransportError, OSError) as e:
            f = self._io_fail(e, sent=True)
            return ActResult(False, self.clock.now(), f"{f.code}: {f.msg}; efek tidak diketahui")
        except CDPError as e:
            self._dialog = None
            return self._reject(f"dialog sudah tidak ada: {_short(e.message, 80)}")
        self._dialog = None
        return ActResult(True, self.clock.now(),
                         f"dialog {d['type']} {'diterima' if spec['accept'] else 'ditutup'}")

    # ---------------- khusus test (fault injection)

    def _test_cdp(self, method: str, params: dict | None = None, timeout: float = 2.0,
                  browser: bool = False) -> dict:
        """Hanya untuk test: kirim perintah CDP mentah (mis. Page.crash)."""
        with self._lock:
            return self._cdp.call(method, params, deadline=time.monotonic() + timeout,
                                  browser=browser)
