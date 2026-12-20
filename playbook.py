"""Playbook perantara live: model data, loader JSON ketat, dan validator.

Playbook adalah aturan terstruktur yang disetujui supervisor (Muse/pengguna),
bukan prompt bebas. Executor hanya boleh menjalankan aksi yang tertulis di
sini, untuk state yang tertulis di sini, dan wajib memverifikasi transisinya.

Format JSON (contoh lengkap di playbooks/*.json):

    {
      "name": "contoh", "version": 1,
      "goal": ["done"],
      "allowed_actions": ["open_job", "submit", "dismiss_popup"],
      "sensitive_states": ["login_required"],
      "interrupts": ["popup_notice"],
      "initial": ["home"],
      "goal_min_confidence": 0.9,
      "limits": {"deadline_s": 30, "stale_after_s": 2, "poll_s": 0.02},
      "rules": [
        {"state": "home", "do": ["open_job"], "expect": ["loading"],
         "timeout_s": 2, "retry": 1, "retry_safe": true},
        {"state": "loading", "expect": ["job_form"], "max_wait_s": 5},
        {"state": "popup_notice", "do": ["dismiss_popup"], "timeout_s": 1}
      ]
    }

- Rule dengan "do" = rule aksi: wajib timeout_s > 0, expect tidak kosong.
- Rule tanpa "do" = rule tunggu (mis. loading): wajib max_wait_s > 0,
  tidak boleh retry.
- retry > 0 hanya boleh bila retry_safe = true (aksi aman diulang).
- State sensitif (login, pembayaran, CAPTCHA, ...) tidak boleh punya "do";
  kernel selalu eskalasi saat melihatnya, berapa pun confidence-nya.
- Interrupt = state yang bisa muncul kapan saja (popup). Rule-nya boleh
  tanpa expect: berarti "selesai bila sudah pindah ke state dikenal lain".
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping

# Label cadangan perception: "tidak bisa mengklasifikasi". Tidak boleh
# dipakai sebagai nama state di playbook.
UNKNOWN = "unknown"

# Jaring pengaman: nama state ini selalu dianggap sensitif, digabung dengan
# sensitive_states milik playbook. Pencocokan nama persis, bukan heuristik.
DEFAULT_SENSITIVE_STATES = frozenset({
    "login_required", "password_required", "otp_required",
    "captcha", "captcha_required", "payment_required", "purchase_confirm",
})


class PlaybookError(ValueError):
    """Playbook ditolak; .errors berisi semua alasan (bukan hanya yang pertama)."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("playbook tidak valid:\n- " + "\n- ".join(self.errors))


@dataclass(frozen=True)
class Limits:
    deadline_s: float = 60.0          # batas waktu total satu run
    stale_after_s: float = 2.0        # observasi lebih tua dari ini = basi
    poll_s: float = 0.05              # jeda antar observasi saat menunggu
    max_steps: int = 100              # batas total rule yang dijalankan
    max_visits: int = 5               # batas kunjungan per state (anti-loop)
    observe_timeout_s: float = 2.0    # batas satu panggilan observe()
    act_timeout_s: float = 2.0        # batas satu panggilan act()
    unknown_grace_s: float = 0.0      # toleransi "unknown"/keyakinan rendah sebelum eskalasi


@dataclass(frozen=True)
class Rule:
    state: str
    do: tuple[str, ...] = ()
    expect: tuple[str, ...] = ()
    timeout_s: float | None = None    # rule aksi: batas verifikasi per percobaan
    retry: int = 0
    retry_safe: bool = False
    min_confidence: float = 0.85
    max_wait_s: float | None = None   # rule tunggu: batas total menunggu
    max_visits: int | None = None     # None = pakai limits.max_visits
    note: str = ""

    @property
    def is_wait(self) -> bool:
        return not self.do


@dataclass(frozen=True, eq=False)
class Playbook:
    name: str
    version: str
    goal: frozenset[str]
    rules: Mapping[str, Rule]
    allowed_actions: frozenset[str]
    sensitive_states: frozenset[str] = frozenset()
    interrupts: frozenset[str] = frozenset()
    initial: frozenset[str] = frozenset()
    goal_min_confidence: float = 0.9
    limits: Limits = field(default_factory=Limits)
    description: str = ""

    @property
    def sensitive(self) -> frozenset[str]:
        """State sensitif efektif: milik playbook + jaring pengaman bawaan."""
        return self.sensitive_states | DEFAULT_SENSITIVE_STATES

    def known_states(self) -> frozenset[str]:
        return frozenset(self.rules) | self.goal | self.sensitive

    def min_confidence_for(self, state: str) -> float:
        rule = self.rules.get(state)
        if rule is not None:
            return rule.min_confidence
        if state in self.goal:
            return self.goal_min_confidence
        return 1.0


# --------------------------------------------------------------------------
# JSON ketat

def _reject_constant(name: str) -> Any:
    raise ValueError(f"nilai {name} tidak diizinkan")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"kunci duplikat: {key!r}")
        out[key] = value
    return out


def loads_strict(text: str) -> Any:
    """json.loads yang menolak kunci duplikat dan NaN/Infinity."""
    return json.loads(text, object_pairs_hook=_no_duplicate_keys,
                      parse_constant=_reject_constant)


def load_json_file(path: str | Path) -> Any:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise PlaybookError([f"tidak bisa membaca {p}: {e}"]) from None
    try:
        return loads_strict(text)
    except ValueError as e:
        raise PlaybookError([f"JSON tidak valid ({p.name}): {e}"]) from None


# --------------------------------------------------------------------------
# Parsing (struktur & tipe)

_TOP_KEYS = {"name", "version", "description", "notes", "goal", "allowed_actions",
             "sensitive_states", "interrupts", "initial", "goal_min_confidence",
             "limits", "rules"}
_TOP_REQUIRED = {"name", "version", "goal", "allowed_actions", "rules"}
_RULE_KEYS = {"state", "do", "expect", "timeout_s", "retry", "retry_safe",
              "min_confidence", "max_wait_s", "max_visits", "note"}
_LIMIT_INT_KEYS = {"max_steps", "max_visits"}
_LIMIT_KEYS = {f.name for f in fields(Limits)}


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str_list(obj: Mapping, key: str, where: str, errors: list[str]) -> tuple[str, ...]:
    v = obj.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        errors.append(f"{where}: {key!r} wajib list string tidak kosong")
        return ()
    if len(set(v)) != len(v):
        errors.append(f"{where}: {key!r} berisi duplikat")
    return tuple(v)


def _parse_rule(i: int, raw: Any, errors: list[str]) -> Rule | None:
    where = f"rules[{i}]"
    if not isinstance(raw, dict):
        errors.append(f"{where}: rule wajib objek")
        return None
    state = raw.get("state")
    if isinstance(state, str) and state.strip():
        where = f"rule {state!r}"
    else:
        errors.append(f"{where}: 'state' wajib string tidak kosong")
        state = None
    for k in sorted(raw.keys() - _RULE_KEYS):
        errors.append(f"{where}: kunci tidak dikenal {k!r}")
    n_err = len(errors)
    do = _str_list(raw, "do", where, errors)
    expect = _str_list(raw, "expect", where, errors)
    kw: dict[str, Any] = {}
    for key in ("timeout_s", "max_wait_s"):
        if key in raw:
            if not _is_num(raw[key]):
                errors.append(f"{where}: {key!r} wajib angka")
            else:
                kw[key] = float(raw[key])
    if "min_confidence" in raw:
        if not _is_num(raw["min_confidence"]):
            errors.append(f"{where}: 'min_confidence' wajib angka")
        else:
            kw["min_confidence"] = float(raw["min_confidence"])
    for key in ("retry", "max_visits"):
        if key in raw:
            if not _is_int(raw[key]):
                errors.append(f"{where}: {key!r} wajib bilangan bulat")
            else:
                kw[key] = raw[key]
    if "retry_safe" in raw:
        if not isinstance(raw["retry_safe"], bool):
            errors.append(f"{where}: 'retry_safe' wajib true/false")
        else:
            kw["retry_safe"] = raw["retry_safe"]
    if "note" in raw:
        if not isinstance(raw["note"], str):
            errors.append(f"{where}: 'note' wajib string")
        else:
            kw["note"] = raw["note"]
    if state is None or len(errors) != n_err:
        return None
    return Rule(state=state, do=do, expect=expect, **kw)


def _parse_limits(raw: Any, errors: list[str]) -> Limits:
    if raw is None:
        return Limits()
    if not isinstance(raw, dict):
        errors.append("'limits' wajib objek")
        return Limits()
    kw: dict[str, Any] = {}
    for k in sorted(raw.keys() - _LIMIT_KEYS):
        errors.append(f"limits: kunci tidak dikenal {k!r}")
    for k in raw.keys() & _LIMIT_KEYS:
        v = raw[k]
        if k in _LIMIT_INT_KEYS:
            if not _is_int(v):
                errors.append(f"limits: {k!r} wajib bilangan bulat")
                continue
            kw[k] = v
        else:
            if not _is_num(v):
                errors.append(f"limits: {k!r} wajib angka")
                continue
            kw[k] = float(v)
    return Limits(**kw)


def parse_playbook(obj: Any, capabilities: Iterable[str] | None = None) -> Playbook:
    """Bangun Playbook dari objek JSON lalu validasi. Gagal -> PlaybookError."""
    if not isinstance(obj, dict):
        raise PlaybookError(["playbook wajib objek JSON"])
    errors: list[str] = []
    for k in sorted(obj.keys() - _TOP_KEYS):
        errors.append(f"kunci tidak dikenal di playbook: {k!r}")
    for k in sorted(_TOP_REQUIRED - obj.keys()):
        errors.append(f"kunci wajib hilang: {k!r}")

    name = obj.get("name")
    if not (isinstance(name, str) and name.strip()):
        errors.append("'name' wajib string tidak kosong")
    version = obj.get("version")
    if not ((_is_int(version) or isinstance(version, str)) and str(version).strip()):
        errors.append("'version' wajib bilangan bulat atau string")
    for key in ("description", "notes"):
        if key in obj and not isinstance(obj[key], str):
            errors.append(f"{key!r} wajib string")

    goal = _str_list(obj, "goal", "playbook", errors)
    allowed = _str_list(obj, "allowed_actions", "playbook", errors)
    sensitive = _str_list(obj, "sensitive_states", "playbook", errors)
    interrupts = _str_list(obj, "interrupts", "playbook", errors)
    initial = _str_list(obj, "initial", "playbook", errors)

    gmc = obj.get("goal_min_confidence", 0.9)
    if not _is_num(gmc):
        errors.append("'goal_min_confidence' wajib angka")
        gmc = 0.9

    rules: dict[str, Rule] = {}
    raw_rules = obj.get("rules", [])
    if not isinstance(raw_rules, list) or not raw_rules:
        errors.append("'rules' wajib list rule yang tidak kosong")
        raw_rules = []
    for i, raw in enumerate(raw_rules):
        rule = _parse_rule(i, raw, errors)
        if rule is None:
            continue
        if rule.state in rules:
            errors.append(f"rule {rule.state!r} didefinisikan lebih dari sekali")
            continue
        rules[rule.state] = rule

    limits = _parse_limits(obj.get("limits"), errors)
    if errors:
        raise PlaybookError(errors)

    pb = Playbook(
        name=name.strip(), version=str(version), goal=frozenset(goal),
        rules=MappingProxyType(rules), allowed_actions=frozenset(allowed),
        sensitive_states=frozenset(sensitive), interrupts=frozenset(interrupts),
        initial=frozenset(initial), goal_min_confidence=float(gmc),
        limits=limits, description=str(obj.get("description", "")),
    )
    errors = validate(pb, capabilities)
    if errors:
        raise PlaybookError(errors)
    return pb


def load_playbook(path: str | Path, capabilities: Iterable[str] | None = None) -> Playbook:
    return parse_playbook(load_json_file(path), capabilities)


# --------------------------------------------------------------------------
# Validasi semantik (dipakai juga oleh Executor untuk playbook buatan kode)

def _validate_limits(lim: Limits, errs: list[str]) -> None:
    for name in ("deadline_s", "stale_after_s", "poll_s", "observe_timeout_s", "act_timeout_s"):
        if not getattr(lim, name) > 0:
            errs.append(f"limits: {name} wajib > 0")
    if lim.unknown_grace_s < 0:
        errs.append("limits: unknown_grace_s wajib >= 0")
    for name in ("max_steps", "max_visits"):
        if getattr(lim, name) < 1:
            errs.append(f"limits: {name} wajib >= 1")


def _states_reaching_goal(pb: Playbook) -> set[str]:
    """State yang punya jalur (lewat expect) ke goal.

    Interrupt tanpa expect dianggap transparan (kembali ke state asal),
    sehingga diperlakukan seolah bisa mencapai goal.
    """
    good = set(pb.goal)
    for s in pb.interrupts:
        r = pb.rules.get(s)
        if r is not None and not r.expect:
            good.add(s)
    changed = True
    while changed:
        changed = False
        for state, r in pb.rules.items():
            if state in good or state in pb.sensitive:
                continue
            if any(e in good for e in r.expect):
                good.add(state)
                changed = True
    return good


def validate(pb: Playbook, capabilities: Iterable[str] | None = None) -> list[str]:
    """Kembalikan daftar kesalahan (kosong = valid)."""
    errs: list[str] = []
    caps = None if capabilities is None else frozenset(capabilities)
    sens = pb.sensitive
    rules = pb.rules

    if not pb.goal:
        errs.append("goal wajib berisi minimal satu state")
    every = set(rules) | pb.goal | pb.sensitive_states | pb.interrupts | pb.initial
    if UNKNOWN in every:
        errs.append(f"{UNKNOWN!r} adalah label cadangan perception, tidak boleh jadi state playbook")
    if not 0 < pb.goal_min_confidence <= 1:
        errs.append("goal_min_confidence wajib di (0, 1]")
    for s in sorted(pb.goal & sens):
        errs.append(f"state goal {s!r} juga sensitif")
    for s in sorted(pb.goal & pb.interrupts):
        errs.append(f"state goal {s!r} tidak boleh jadi interrupt")
    for s in sorted(pb.interrupts & sens):
        errs.append(f"interrupt {s!r} tidak boleh sensitif (state sensitif selalu eskalasi)")
    for s in sorted(pb.goal & set(rules)):
        errs.append(f"state goal {s!r} tidak boleh punya rule (executor berhenti saat goal tercapai)")
    for s in sorted(pb.interrupts - set(rules)):
        errs.append(f"interrupt {s!r} wajib punya rule")
    for s in sorted(pb.initial - set(rules) - pb.goal):
        errs.append(f"initial {s!r} tidak punya rule dan bukan goal")
    _validate_limits(pb.limits, errs)

    known = pb.known_states()
    for state, r in rules.items():
        where = f"rule {state!r}"
        if r.state != state:
            errs.append(f"{where}: kunci mapping tidak sama dengan rule.state {r.state!r}")
        if state in sens:
            if r.do:
                errs.append(f"{where}: state sensitif tidak boleh punya 'do' "
                            "(selalu eskalasi ke supervisor/pengguna)")
            continue
        if not 0 < r.min_confidence <= 1:
            errs.append(f"{where}: min_confidence wajib di (0, 1]")
        if r.max_visits is not None and r.max_visits < 1:
            errs.append(f"{where}: max_visits wajib >= 1")
        if r.retry < 0:
            errs.append(f"{where}: retry wajib >= 0")
        if r.do:
            if r.timeout_s is None or not r.timeout_s > 0:
                errs.append(f"{where}: rule aksi wajib timeout_s > 0")
            if r.max_wait_s is not None:
                errs.append(f"{where}: max_wait_s hanya untuk rule tunggu (tanpa 'do')")
            if r.retry > 0 and not r.retry_safe:
                errs.append(f"{where}: retry={r.retry} wajib retry_safe=true "
                            "(hanya aksi yang aman diulang boleh di-retry)")
            for a in r.do:
                if a not in pb.allowed_actions:
                    errs.append(f"{where}: aksi {a!r} tidak ada di allowed_actions")
                if caps is not None and a not in caps:
                    errs.append(f"{where}: aksi {a!r} tidak didukung adapter (capabilities)")
        else:
            if r.max_wait_s is None or not r.max_wait_s > 0:
                errs.append(f"{where}: rule tunggu (tanpa 'do') wajib max_wait_s > 0")
            if r.timeout_s is not None:
                errs.append(f"{where}: timeout_s tidak berlaku untuk rule tunggu; pakai max_wait_s")
            if r.retry:
                errs.append(f"{where}: rule tunggu tidak boleh retry")
        if not r.expect and state not in pb.interrupts:
            errs.append(f"{where}: expect wajib diisi (state hasil yang diterima)")
        for e in r.expect:
            if e == state:
                errs.append(f"{where}: expect tidak boleh berisi state asalnya sendiri "
                            "(verifikasi jadi tak bermakna)")
            elif e not in known:
                errs.append(f"{where}: expect {e!r} tidak dikenal (bukan rule, goal, atau state sensitif)")

    if pb.goal:
        good = _states_reaching_goal(pb)
        starts = set(pb.initial) | {s for s in rules if s not in sens and s not in pb.interrupts}
        for s in sorted(starts - good):
            errs.append(f"goal tidak terjangkau dari state {s!r}")
    return errs
