"""Kontrak policy hasil pelajaran Muse Bridge (26 Des 2026).

Modul ini adalah policy murni + ledger affirmation yang dapat dipakai
live-executor dan dijadikan golden vectors untuk aplikasi Bridge di repo
lain. Ia tidak mengklaim menegakkan apa pun di aplikasi Android itu
sendiri: penegakan di repo ini terjadi di titik panggil nyata
(`uiautomator_probe.run_uiautomator_dump`, `android_live.MappingSession`,
`AndroidAdapter.act`, dan batas tulis `daemon.EventLog`).

Prinsip yang dibawa dari tes perangkat Muse Bridge 0.2.0-0.2.5:

- Afirmasi berencana lokal adalah jalur default. Opsi membawa rencana/
  batch, konteks, risiko, syarat layar, dan expiry; timeout berarti
  tidak ada aksi. Hasil harus tercatat sebelum sesi dianggap selesai.
- Pengumpulan data berkelanjutan/batch, bukan single-action. Label
  recording harus jujur: Recording, Paused by automation, Paused by
  you, Accessibility restarting, atau Stopped. Kill switch tidak pernah
  tampil sebagai Recording.
- `uiautomator dump` adalah intervensi, bukan observasi pasif. Pada
  satu Redmi 13C/MIUI yang diuji (26 Des 2026), idle 5 menit tanpa
  dump tidak menghasilkan unbind accessibility, sedangkan tiga dump
  terkontrol masing-masing menyebabkan unbind/reconnect sekitar
  1,7-2,7 detik. Itu bukti satu perangkat/ROM, bukan jaminan umum.
- Shadow tidak pernah `executed`. Run di layar salah escalate tanpa
  tap buta. Aksi bergantung layar butuh bukti kuat; aksi global hanya
  bebas dari syarat bukti layar, bukan dari kill switch.
- Dump notifikasi penuh dilarang tanpa filter/redaksi. Utamakan
  layout/event/JPEG kecil; screenshot penuh hanya keyframe opt-in.
- Diagnosis hanya memuat generation/cause/gap dan metadata allowlist,
  tanpa isi layar, token, atau nama paket non-allowlist.

Semua fungsi waktu menerima `now` eksplisit agar deterministik dites.
"""
from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

# ---------------------------------------------------------------------------
# Guard uiautomator dump

DUMP_PURPOSES = frozenset({"initial_native_probe"})
DUMP_REFUSAL_REASONS = frozenset({
    "purpose_not_initial_native_probe",
    "per_hop_verification",
    "recording_active",
    "accessibility_session_active",
    "important_action_active",
    "foreground_generation_already_probed",
    "cooldown",
    "invalid_context",
})


@dataclass(frozen=True)
class DumpContext:
    """Konteks satu permintaan dump. `foreground_generation` berubah
    setiap aplikasi foreground berganti; satu generasi hanya boleh
    diprobe sekali."""

    purpose: str = "initial_native_probe"
    foreground_generation: int = 0
    per_hop_verification: bool = False
    recording_active: bool = False
    accessibility_session_active: bool = False
    important_action_active: bool = False


@dataclass(frozen=True)
class DumpDecision:
    allowed: bool
    reason: str
    intervention: Mapping[str, Any]


@dataclass
class DumpGate:
    """Gate dump dengan cooldown dan catatan intervensi.

    `device_profile` menyimpan bukti perangkat apa adanya, bukan
    konstanta global. Default adalah profil Redmi 13C/MIUI dari tes
    Muse Bridge; perangkat lain wajib membawa profilnya sendiri.
    """

    cooldown_s: float = 20.0
    device_profile: Mapping[str, Any] = field(default_factory=lambda: {
        "device": "Redmi 13C",
        "rom": "MIUI (Android 13)",
        "evidence_date": "2026-12-26",
        "idle_without_dump_s": 300,
        "controlled_dumps": 3,
        "reconnect_gap_s": [1.7, 2.7],
        "scope": "one device, one ROM; not a general guarantee",
    })
    interventions: list[dict[str, Any]] = field(default_factory=list)
    _probed_generations: set[int] = field(default_factory=set)
    _last_allowed_at: float | None = None

    def allow_dump(self, context: DumpContext, *, now: float) -> DumpDecision:
        reason = self._refusal_reason(context, now)
        allowed = reason == "allowed"
        intervention = {
            "type": "uiautomator_dump_intervention",
            "at": now,
            "allowed": allowed,
            "reason": reason,
            "purpose": context.purpose,
            "foreground_generation": context.foreground_generation,
            "per_hop_verification": context.per_hop_verification,
            "recording_active": context.recording_active,
            "accessibility_session_active": context.accessibility_session_active,
            "important_action_active": context.important_action_active,
            "device_profile": dict(self.device_profile),
        }
        self.interventions.append(intervention)
        if allowed:
            self._probed_generations.add(context.foreground_generation)
            self._last_allowed_at = now
        return DumpDecision(allowed, reason, intervention)

    def _refusal_reason(self, context: DumpContext, now: float) -> str:
        if not isinstance(context.foreground_generation, int) \
                or isinstance(context.foreground_generation, bool) \
                or context.foreground_generation < 0:
            return "invalid_context"
        if context.purpose not in DUMP_PURPOSES:
            return "purpose_not_initial_native_probe"
        if context.per_hop_verification:
            return "per_hop_verification"
        if context.recording_active:
            return "recording_active"
        if context.accessibility_session_active:
            return "accessibility_session_active"
        if context.important_action_active:
            return "important_action_active"
        if context.foreground_generation in self._probed_generations:
            return "foreground_generation_already_probed"
        if self._last_allowed_at is not None \
                and now - self._last_allowed_at < self.cooldown_s:
            return "cooldown"
        return "allowed"


def classify_accessibility_stability(
        events: Iterable[Mapping[str, Any]], *,
        dump_times: Iterable[float],
        churn_window_s: float = 5.0) -> dict[str, Any]:
    """Pisahkan unbind idle dari churn sesudah dump.

    `events` berisi transisi dengan kunci `at` dan `kind`. Unbind yang
    terjadi dalam `churn_window_s` sesudah dump terdaftar dihitung
    churn intervensi; unbind lain adalah idle/other dan tidak boleh
    disembunyikan oleh angka churn.
    """
    dumps = sorted(float(t) for t in dump_times)
    idle_unbinds = 0
    churn_unbinds = 0
    reconnect_gaps: list[float] = []
    for event in events:
        if event.get("kind") == "unbind":
            at = float(event["at"])
            if any(0.0 <= at - dump_at <= churn_window_s for dump_at in dumps):
                churn_unbinds += 1
            else:
                idle_unbinds += 1
        elif event.get("kind") == "reconnect" \
                and isinstance(event.get("gap_s"), (int, float)):
            reconnect_gaps.append(float(event["gap_s"]))
    return {
        "idle_unbinds": idle_unbinds,
        "churn_unbinds_after_dump": churn_unbinds,
        "reconnect_gaps_s": reconnect_gaps,
        "dump_count": len(dumps),
    }


# ---------------------------------------------------------------------------
# Afirmasi berencana lokal

AFFIRMATION_TERMINAL = frozenset({
    "executed", "answered", "failed", "timed_out", "answered_late",
    "refused_no_effect", "failed_unknown_effect", "cancelled",
})
AFFIRMATION_STATUSES = AFFIRMATION_TERMINAL | {"pending", "running"}


@dataclass(frozen=True)
class AffirmationOption:
    """Satu opsi yang membawa rencana lokalnya sendiri.

    `plan` adalah batch langkah deklaratif yang sudah disiapkan sebelum
    user memilih. `screen_requirement` dicek ulang saat eksekusi, bukan
    hanya saat prompt ditampilkan.
    """

    label: str
    plan: tuple[Mapping[str, Any], ...] = ()
    context: str = ""
    risk: str = "normal"  # navigation | normal | risky
    screen_requirement: Mapping[str, Any] = field(default_factory=dict)
    answer_only: bool = False

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("label opsi wajib tidak kosong")
        if self.risk not in ("navigation", "normal", "risky"):
            raise ValueError(f"risk tidak dikenal: {self.risk!r}")
        if not self.answer_only and not self.plan:
            raise ValueError("opsi executable wajib membawa plan/batch lokal")
        if not self.answer_only and not self.screen_requirement:
            raise ValueError(
                "opsi executable wajib membawa screen_requirement tidak kosong")


@dataclass
class AffirmationRecord:
    id: str
    question: str
    options: tuple[AffirmationOption, ...]
    created_at: float
    expires_at: float
    status: str = "pending"
    chosen_label: str | None = None
    detail: str = ""
    finished_at: float | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "question": self.question,
            "options": [
                {
                    "label": option.label,
                    "plan": [dict(step) for step in option.plan],
                    "context": option.context,
                    "risk": option.risk,
                    "screen_requirement": dict(option.screen_requirement),
                    "answer_only": option.answer_only,
                }
                for option in self.options
            ],
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "chosen_label": self.chosen_label,
            "detail": self.detail,
            "finished_at": self.finished_at,
        }


class AffirmationLedger:
    """Ledger affirmation idempoten dengan event sink persisten.

    Event sink menerima dict `affirmation_*`; di daemon repo ini sink
    yang dimaksud adalah `EventLog.append`, bukan berkas JSONL kedua.
    `recover()` membangun ulang ledger dari event lama dan mengubah
    entri `running` yang tertinggal crash menjadi
    `failed_unknown_effect` (efek tidak diketahui, tidak pernah
    `executed`).
    """

    def __init__(self, event_sink: Callable[[dict[str, Any]], None] | None = None):
        self.event_sink = event_sink
        self.records: dict[str, AffirmationRecord] = {}
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def _emit(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        if self.event_sink is not None:
            self.event_sink(event)

    def create(self, question: str, options: Iterable[AffirmationOption], *,
               now: float, ttl_s: float) -> AffirmationRecord:
        with self._lock:
            return self._create(question, options, now=now, ttl_s=ttl_s)

    def _create(self, question: str, options: Iterable[AffirmationOption], *,
                now: float, ttl_s: float) -> AffirmationRecord:
        options = tuple(options)
        if not question.strip():
            raise ValueError("question wajib tidak kosong")
        if not options:
            raise ValueError("affirmation wajib punya opsi")
        if ttl_s <= 0:
            raise ValueError("ttl_s wajib positif")
        record = AffirmationRecord(
            id=f"aff-{uuid.uuid4()}",
            question=question,
            options=options,
            created_at=now,
            expires_at=now + ttl_s,
        )
        self.records[record.id] = record
        self._emit({"type": "affirmation_created", "at": now,
                    "record": record.public()})
        return record

    def choose(self, affirmation_id: str, label: str, *, now: float,
               current_screen: Mapping[str, Any] | None = None,
               execute: Callable[[AffirmationOption], str] | None = None,
               kill_switch: bool = False) -> AffirmationRecord:
        with self._lock:
            return self._choose(
                affirmation_id, label, now=now,
                current_screen=current_screen, execute=execute,
                kill_switch=kill_switch)

    def _choose(self, affirmation_id: str, label: str, *, now: float,
                current_screen: Mapping[str, Any] | None = None,
                execute: Callable[[AffirmationOption], str] | None = None,
                kill_switch: bool = False) -> AffirmationRecord:
        record = self._record(affirmation_id)
        if record.status != "pending":
            return record  # idempoten: jawaban kedua tidak mengeksekusi lagi
        if kill_switch:
            return self._finish(record, "cancelled", now,
                                "kill switch aktif; tidak ada aksi")
        if now > record.expires_at:
            return self._finish(record, "answered_late", now,
                                "jawaban datang setelah expiry; tidak dieksekusi")
        option = next((o for o in record.options if o.label == label), None)
        if option is None:
            record.detail = f"label {label!r} tidak ada; prompt tetap pending"
            return record
        record.chosen_label = label
        if option.answer_only:
            return self._finish(record, "answered", now,
                                "jawaban dicatat; tidak ada rencana yang dijalankan")
        if not _screen_requirement_met(option.screen_requirement,
                                       current_screen or {}):
            return self._finish(
                record, "refused_no_effect", now,
                "syarat layar tidak terpenuhi saat eksekusi; tidak ada aksi")
        if execute is None:
            return self._finish(record, "refused_no_effect", now,
                                "executor lokal tidak tersedia; tidak ada aksi")
        record.status = "running"
        self._emit({"type": "affirmation_running", "at": now,
                    "record": record.public()})
        try:
            detail = execute(option)
        except Exception as exc:  # efek mungkin sudah terjadi sebagian
            return self._finish(record, "failed_unknown_effect", now,
                                f"executor gagal: {exc.__class__.__name__}")
        return self._finish(record, "executed", now, detail or "rencana selesai")

    def expire(self, affirmation_id: str, *, now: float) -> AffirmationRecord:
        with self._lock:
            return self._expire(affirmation_id, now=now)

    def _expire(self, affirmation_id: str, *, now: float) -> AffirmationRecord:
        record = self._record(affirmation_id)
        if record.status == "pending" and now > record.expires_at:
            return self._finish(record, "timed_out", now,
                                "waktu habis; tidak ada aksi")
        return record

    def cancel_all_pending(self, *, now: float,
                           detail: str = "kill switch aktif") -> tuple[AffirmationRecord, ...]:
        with self._lock:
            return self._cancel_all_pending(now=now, detail=detail)

    def _cancel_all_pending(self, *, now: float,
                            detail: str) -> tuple[AffirmationRecord, ...]:
        cancelled = []
        for record in self.records.values():
            if record.status == "pending":
                cancelled.append(self._finish(record, "cancelled", now, detail))
        return tuple(cancelled)

    def _record(self, affirmation_id: str) -> AffirmationRecord:
        try:
            return self.records[affirmation_id]
        except KeyError:
            raise KeyError(f"affirmation tidak dikenal: {affirmation_id}") from None

    def _finish(self, record: AffirmationRecord, status: str, now: float,
                detail: str) -> AffirmationRecord:
        if status not in AFFIRMATION_TERMINAL:
            raise ValueError(f"status terminal tidak dikenal: {status!r}")
        if record.status in AFFIRMATION_TERMINAL:
            return record
        record.status = status
        record.detail = detail
        record.finished_at = now
        self._emit({"type": "affirmation_result", "at": now,
                    "record": record.public()})
        return record

    @classmethod
    def recover(cls, events: Iterable[Mapping[str, Any]], *, now: float,
                event_sink: Callable[[dict[str, Any]], None] | None = None
                ) -> "AffirmationLedger":
        ledger = cls(event_sink=event_sink)
        for event in events:
            raw = event.get("record")
            if not isinstance(raw, Mapping) or "id" not in raw:
                continue
            try:
                options = tuple(
                    AffirmationOption(
                        label=str(option["label"]),
                        plan=tuple(dict(step) for step in option.get("plan", ())),
                        context=str(option.get("context", "")),
                        risk=str(option.get("risk", "normal")),
                        screen_requirement=dict(
                            option.get("screen_requirement", {})),
                        answer_only=bool(option.get("answer_only", False)),
                    )
                    for option in raw.get("options", ())
                )
                record = AffirmationRecord(
                    id=str(raw["id"]),
                    question=str(raw.get("question", "")),
                    options=options,
                    created_at=float(raw.get("created_at", now)),
                    expires_at=float(raw.get("expires_at", now)),
                    status=str(raw.get("status", "pending")),
                    chosen_label=raw.get("chosen_label"),
                    detail=str(raw.get("detail", "")),
                    finished_at=raw.get("finished_at"),
                )
            except (KeyError, TypeError, ValueError):
                continue  # record malformed dilewati, bukan crash recovery
            ledger.records[record.id] = record
        for record in ledger.records.values():
            if record.status == "running":
                ledger._finish(
                    record, "failed_unknown_effect", now,
                    "proses berhenti saat running; efek tidak diketahui")
        return ledger


def event_log_sink(log: Any) -> Callable[[dict[str, Any]], None]:
    """Adapter AffirmationLedger -> daemon.EventLog.append.

    EventLog menerima (type_, run_id, sha, **data), sedangkan ledger
    mengeluarkan satu dict. Adapter ini menaruh record di level atas
    agar AffirmationLedger.recover() dapat membaca JSONL daemon.
    """
    def sink(event: dict[str, Any]) -> None:
        log.append(event["type"], record=event["record"], at=event["at"])
    return sink


def _screen_requirement_met(requirement: Mapping[str, Any],
                            current: Mapping[str, Any]) -> bool:
    for key, expected in requirement.items():
        if current.get(key) != expected:
            return False
    return True


# ---------------------------------------------------------------------------
# State recording jujur

RECORDING_LABELS = frozenset({
    "Recording", "Paused by automation", "Paused by you",
    "Accessibility restarting", "Stopped",
})


@dataclass(frozen=True)
class RecordingSignals:
    active: bool = False
    automation_paused: bool = False
    user_paused: bool = False
    accessibility_restarting: bool = False
    kill_switch: bool = False
    signal_age_s: float = 0.0
    contradictory: bool = False


@dataclass(frozen=True)
class RecordingDisplay:
    label: str
    capturing: bool
    gap_reason: str | None
    detail: str


def recording_display(signals: RecordingSignals, *,
                      max_signal_age_s: float = 5.0) -> RecordingDisplay:
    """Prioritas: kill switch > restarting > user pause > automation
    pause. Sinyal basi/kontradiktif jatuh ke Stopped, tidak pernah
    Recording."""
    if signals.kill_switch:
        return RecordingDisplay(
            "Stopped", False, "kill_switch",
            "kill switch aktif; recording berhenti")
    if signals.contradictory or signals.signal_age_s > max_signal_age_s:
        return RecordingDisplay(
            "Stopped", False, "unknown_signal",
            "sinyal recording basi/kontradiktif; tidak mengklaim merekam")
    if not signals.active:
        return RecordingDisplay("Stopped", False, None, "recording berhenti")
    if signals.accessibility_restarting:
        return RecordingDisplay(
            "Accessibility restarting", False, "accessibility_restarting",
            "accessibility restart; gap dicatat, tidak menangkap")
    if signals.user_paused:
        detail = "dijeda oleh user; tidak menangkap"
        if signals.automation_paused:
            detail += "; automation juga dijeda"
        return RecordingDisplay("Paused by you", False, "user", detail)
    if signals.automation_paused:
        return RecordingDisplay(
            "Paused by automation", False, "automation_paused",
            "automation dijeda; recording menunggu dan tidak menangkap")
    return RecordingDisplay(
        "Recording", True, None,
        "mengumpulkan batch berkelanjutan dari aplikasi allowlist")


# ---------------------------------------------------------------------------
# Shadow/run dan bukti aksi

SCREEN_DEPENDENT_KINDS = frozenset({"tap", "swipe", "hold", "input_text"})
GLOBAL_KINDS = frozenset({"key", "back", "home", "recents", "notifications"})


@dataclass(frozen=True)
class ActionGateDecision:
    allowed: bool
    status: str
    detail: str


def check_action(kind: str, *, evidence_strong: bool,
                 kill_switch: bool = False,
                 screen_matches: bool = True) -> ActionGateDecision:
    """Gerbang aksi bersama.

    Aksi bergantung layar (tap/swipe/hold/input) butuh layar cocok dan
    bukti kuat. Aksi global bebas dari syarat bukti layar, tetapi tetap
    tunduk pada kill switch. Layar salah berarti escalate, bukan tap
    buta.
    """
    if kill_switch:
        return ActionGateDecision(False, "refused_no_effect",
                                  "kill switch aktif; tidak ada aksi")
    if kind in SCREEN_DEPENDENT_KINDS:
        if not screen_matches:
            return ActionGateDecision(
                False, "escalate",
                "layar tidak cocok; escalate tanpa tap buta")
        if not evidence_strong:
            return ActionGateDecision(
                False, "escalate",
                "bukti layar belum kuat untuk aksi bergantung layar")
        return ActionGateDecision(True, "allowed", "bukti layar kuat")
    if kind in GLOBAL_KINDS:
        return ActionGateDecision(
            True, "allowed",
            "aksi global; bebas syarat bukti layar, kill switch tetap berlaku")
    return ActionGateDecision(False, "refused_no_effect",
                              f"kind aksi tidak dikenal: {kind!r}")


@dataclass(frozen=True)
class ShadowDecision:
    status: str  # shadow_would_act | shadow_no_act | shadow_error
    executed: bool
    detail: str


def evaluate_shadow(kind: str, *, evidence_strong: bool,
                    screen_matches: bool = True,
                    kill_switch: bool = False) -> ShadowDecision:
    """Shadow menilai tanpa menjalankan. Statusnya tidak pernah
    `executed`, dan hasilnya tidak boleh masuk habit/fast-path,
    transisi terverifikasi, atau benchmark aksi nyata."""
    gate = check_action(kind, evidence_strong=evidence_strong,
                        screen_matches=screen_matches,
                        kill_switch=kill_switch)
    if gate.allowed:
        return ShadowDecision("shadow_would_act", False,
                              "shadow: akan bertindak; tidak dijalankan")
    return ShadowDecision("shadow_no_act", False,
                          f"shadow: akan menunggu/escalate ({gate.detail})")


# ---------------------------------------------------------------------------
# Redaksi notifikasi, diagnosis, dan preferensi capture

NOTIFICATION_ALLOWED_KEYS = frozenset({
    "package", "category", "posted_at", "importance", "ongoing",
    "clearable", "group_key_hash",
})
_SECRET_PATTERNS = (
    re.compile(r"\b\d{4,8}\b"),  # kode numerik pendek
    re.compile(r"(?i)\b(?:otp|code|kode|token|password|pin)\b\s*[:#-]?\s*\S+"),
    re.compile(r"\b[A-Za-z0-9_-]{24,}\b"),  # token panjang
)


def redact_notification(raw: Mapping[str, Any], *,
                        allowed_packages: Iterable[str]) -> dict[str, Any]:
    """Allowlist key + allowlist package. Body/title/text dibuang secara
    default; regex kode/token hanya lapisan kedua pada string yang
    lolos allowlist. Ini bukan klaim redaksi lengkap."""
    allowed = set(allowed_packages)
    package = raw.get("package")
    if package not in allowed:
        return {"package": "not_allowed", "redacted": True}
    out: dict[str, Any] = {"redacted": True}
    for key in NOTIFICATION_ALLOWED_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, str):
            for pattern in _SECRET_PATTERNS:
                value = pattern.sub("[redacted]", value)
        out[key] = value
    return out


DIAGNOSIS_ALLOWED_KEYS = frozenset({
    "generation", "cause", "reconnect_gap_s", "listed", "flag",
    "other_services", "pid", "uptime_s", "bound", "battery_exempt",
    "background_restricted", "prev_exit_reason", "last_trigger",
    "recording_reason", "at",
})


def validate_diagnosis(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Skema allowlist diagnosis accessibility. Key tidak dikenal
    ditolak, bukan disaring diam-diam."""
    unknown = set(raw) - DIAGNOSIS_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"key diagnosis tidak dikenal: {sorted(unknown)}")
    code_keys = {"cause", "prev_exit_reason", "last_trigger",
                 "recording_reason"}
    bool_keys = {"listed", "flag", "bound", "battery_exempt",
                 "background_restricted"}
    number_keys = {"generation", "reconnect_gap_s", "other_services",
                   "pid", "uptime_s", "at"}
    for key, value in raw.items():
        if key in code_keys:
            if not isinstance(value, str) \
                    or not re.fullmatch(r"[a-z0-9_]{1,40}", value):
                raise ValueError(f"nilai diagnosis {key} wajib kode snake_case")
        elif key in bool_keys:
            if not isinstance(value, bool):
                raise ValueError(f"nilai diagnosis {key} wajib boolean")
        elif key in number_keys:
            if isinstance(value, bool) \
                    or not isinstance(value, (int, float)):
                raise ValueError(f"nilai diagnosis {key} wajib angka")
    return dict(raw)


def capture_plan(*, full_screenshot_opt_in: bool = False,
                 keyframe_reason: str = "") -> dict[str, Any]:
    """Preferensi capture hemat latensi dan data.

    Default: layout/event/JPEG kecil. Screenshot penuh hanya keyframe
    opt-in eksplisit dan tercatat alasannya.
    """
    if full_screenshot_opt_in and not keyframe_reason.strip():
        raise ValueError("keyframe screenshot penuh wajib opt-in dengan alasan")
    return {
        "preferred": ["layout", "event", "small_jpeg"],
        "full_screenshot": bool(full_screenshot_opt_in),
        "full_screenshot_reason": keyframe_reason if full_screenshot_opt_in else "",
        "record_opt_in": bool(full_screenshot_opt_in),
    }
