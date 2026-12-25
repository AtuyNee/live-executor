**English** | [Bahasa Indonesia](README.id.md)

# live-executor — Muse live intermediary for visual navigation

**Muse personal agent live executor**: a local, deterministic
intermediary that gives a Muse agent fast eyes and reflexes —
latest-frame perception, a visual skeleton of interactive rectangles,
habit learning, a state-machine navigator, and adapters for Android
(scrcpy/ADB), browser, HTTP/JSON, and CLI. Muse supervises; this
program executes approved playbook steps locally and escalates
anything unknown or gated.

Keywords: Muse, Muse personal agent, AI agent, automation,
live-executor, visual navigation, skeleton, habit, navigator,
state machine, Android, scrcpy, browser automation, Python.

## Global live intermediary — kernel, daemon, HTTP/CLI/browser/Android adapters, supervisor

A local, deterministic program that executes approved playbook steps,
verifies every transition, and escalates to Muse whenever something
is unknown. Muse is the supervisor (goal, limits, exceptions); this
program is its local eyes and reflexes. Plain-language explanation:
`FLOW.md`. Real-device testing protocol: `TESTING.en.md`. The big
design and per-stage decisions: `ARCHITECTURE.md`.

The global core is not tied to any application: state names,
coordinates, popups, and forbidden actions are application profile
data (example: `profiles/ak_bilibili.py`), not kernel logic.

Run it (core is stdlib-only; the Android modules need numpy, Pillow
for snapshots/atlas, libavcodec for the scrcpy decoder, and
adb + scrcpy-server for a real device):

    python3 -m unittest -v        # 364 tests, ~3.3 minutes (subprocesses, real Chromium, real clock; 5000-case fuzz)
    python3 demo.py               # 5 simulated scenarios
    python3 bench.py              # writes BENCHMARK.md (~30 s; --quick ~7 s)
    python3 bench_browser.py      # BrowserAdapter latency (local Chromium + loopback fixture)

Browser tests need a local Chromium (`BROWSER_TEST_CHROME=/path/chrome`,
`LIVE_EXECUTOR_CHROME`, or `chromium`/`google-chrome` on PATH); without
Chromium those tests are skipped (with a reason), not counted as passed.

Android (20 Dec 2026, proven on a real device, supervised sessions):
- Phase A — persistent scrcpy-server frame pipe → per-packet libavcodec
  decoder (`scrcpy_stream.py`): latest frame only, stale frames dropped,
  no input; passes the fps/lag/restart gates.
- Phase B — START reflex from real frames + settling known popups with a
  hard dismiss limit (max 3, then escalate; the 67× dismiss incident is
  fixed and regression-tested).
- Phase C — safe menu tour (missions/friends/squads/operators/terminal/
  base on the example profile) with transition verification at every step.
- Phase D — main → mail → back route recorded as a habit; the habit
  fast-path is NOT enabled yet (recording + offline tests only).
- `android_flow.py` — session entry decisions: resume from the current
  state, launch only if the app is proven not running, NO force-stop in
  the routine flow, connecting/loading states are waited out patiently,
  a stable unknown = escalate and stop.
- `skeleton.py` / `navigator.py` / `habit.py` / `perception.py` —
  interactive rectangles labeled with function/risk/coordinates, local
  reflexes only for safe/reversible risk, blind = stop input and
  escalate (no guessed tap/back), gated/forbidden never fast-pathed.
- Navigation risk tiers (22 Dec 2026): normal `safe` navigation runs
  fast without layered verification, `reversible` gets light
  verification, `gated`/`forbidden`/ad popups still escalate.
- `uiautomator_probe.py` — offline probe turning native-app UIAutomator
  XML into a risk-classified rectangle skeleton; canvas games are
  detected as `canvas_only`. Candidates found by qre are recorded in
  `QRE-CANDIDATES.md`.
- `input_channel.py` — persistent input channel: one long-lived
  `adb shell` for tap/swipe/key, fallback only if the channel dies
  before the command is sent, ack timeouts are never retried (no double
  taps), circuit breaker. Real data, 22 Dec 2026: clean acks but no
  faster than spawn (p50 525.1 vs 495.7 ms); a batch of 3 taps in one
  shell 473-535 ms vs serial 1,079-1,712 ms.
- `stream_profile.py` — transition verification from latest-frame
  frames, adaptive streaming tiers, safe input batches, loading
  watcher. Real menu hops 591-1,625 ms with a `changed_unverified`
  verdict (no destination template yet). Endfield cloud-game streaming
  via CloudMoon was not reached in the 22 Dec 2026 test because of
  ads/redirects; rewarded ads are waited out then Back, redirects get
  an immediate Back.
- `micro_playbook.py` — a safe 1-5 step plan from the supervisor,
  validated against the skeleton (gated/forbidden/ad popup rejects the
  whole plan), executed locally by the Navigator, screen divergence =
  stop + escalate with no extra tap.
- `android_adapter.py` — latest-frame buffer, ROI template
  classification + debounce, tap/swipe/key allowlist (BACK/HOME),
  state re-check before acting, fixed-argv ADB runner.
- `android_live.py` — state atlas + event monitor, screenrecord/ffmpeg
  frame source (the old path; the main path is now scrcpy_stream).
- `profiles/ak_bilibili.py` — example application profile. Atlas/skeleton
  JSON from mapping a specific device is not included; make your own
  for your device. Device session scripts are not included either.
- `playbooks/android-test.json` + `android-test-back.json` — example
  Settings test playbooks; templates must be calibrated yourself.

Daemon + CLI:

    python3 daemon.py --socket /tmp/le-$UID/d.sock --state-dir ~/.local/state/live-executor &
    python3 cli.py --socket /tmp/le-$UID/d.sock status
    python3 cli.py --socket ... run demo.json --sim happy --wait     # exit 0 = goal, 3 = not goal
    python3 fixture_web.py --port 0 &                               # prints "PORT <n>"
    python3 cli.py --socket ... run browser-job.json --browser http://127.0.0.1:<n>/ --wait
    python3 cli.py --socket ... run browser-job.json --browser http://127.0.0.1:<n>/v/login/ --wait  # -> sensitive
    python3 cli.py --socket ... events --since 0 --follow
    python3 cli.py --socket ... escalations
    python3 cli.py --socket ... resolve esc-XXXXXXXXXXXX --abort --note "reason"

(Default socket: `$LIVE_EXECUTOR_SOCKET`, then `$XDG_RUNTIME_DIR/live-executor/daemon.sock`,
then `/tmp/live-executor-<uid>/daemon.sock`.)

## Contents

Stage 1 (simulation):
- `kernel.py` — `Executor` + data contracts (`Observation`, `Action`,
  `ActResult`, `Transition`, `RunResult`), injected clock.
- `playbook.py` — strict JSON loader + semantic validator.
- `adapters.py` — `SimulatedAdapter`. `demo.py`, `playbooks/demo.json`.
- `test_kernel.py`, `test_playbook.py` — 77 tests.

Stage 2 (19 Dec 2026):
- `http_adapter.py` — `HttpJsonAdapter`, the first real adapter (full
  wire contract in the docstring). `GET /state` → `Observation`,
  `POST /actions` `{kind, target, args, request_id, if_state}` → `ActResult`.
- `fixture_server.py` — stdlib HTTP server (loopback only) with a
  job/wizard state machine and fault injection via query/header/env/`/_control`;
  `FixtureProcess` runs it as a subprocess on an ephemeral port.
- `playbooks/http-job.json` — playbook for that fixture.
- `perception.py` — grayscale frames, PPM P6/PGM P5 parser, downsample,
  aHash/dHash, mean-abs diff, ROI fingerprints (mean/std/dHash), ROI
  template classifier with confidence margin, K-frame debouncer.
- `test_http_adapter.py` (33 tests), `test_perception.py` (27 tests).
- `bench_http.py` — old HTTP benchmark (replaced by `bench.py`, still works).

Stage 3 (19 Dec 2026):
- `daemon.py` — HTTP/JSON daemon over a Unix socket. Endpoints, adapter
  specs, and guarantees are in the module docstring.
- `cli.py` — client + CLI (`status`, `events`, `run`, `runs`, `stop`,
  `escalations`, `resolve`).
- `cli_adapter.py` — `CliJsonAdapter`: a real local API/CLI adapter via
  subprocess. `fixture_cli.py` — CLI fixture with a state file + faults.
- `kernel.py` — small addition: the `on_event` hook (live events to the
  daemon). `http_adapter.parse_state_payload` — shared HTTP/CLI payload parser.
- `test_daemon.py` (38), `test_cli_adapter.py` (30), `test_fuzz.py` (4,
  including 5000 random cases + 2 mutant tests), +3 `on_event` tests in
  `test_kernel.py`.
- `bench.py` -> `BENCHMARK.md`.

Stage 4 (19 Dec 2026):
- `cdp.py` — Chrome DevTools Protocol client over `--remote-debugging-pipe`
  (Unix socketpair, NUL-separated JSON messages, `flatten` page sessions),
  synchronous with no reader thread, a total deadline per operation,
  truncated inbound messages stay intact in the buffer, a truncated
  outbound message closes the transport, stale replies and foreign-session
  events are discarded. (The stage-4 review replaced the WebSocket/TCP-port client.)
- `browser_adapter.py` — `BrowserAdapter` (local headless Chromium) +
  `ChromiumProcess`. Full contract in the module docstring.
- `fixture_web.py` — loopback HTTP server with a home → form → loading →
  review → done flow and 24 fault variants via `/v/<variant>/` paths;
  `FIXTURE_WEB_STATE_RULES` / `FIXTURE_WEB_ACTIONS` presets (code registry).
- `playbooks/browser-job.json`.
- `daemon.py` — `browser` adapter type with the `fixture_web` profile (code
  registry); Chromium starts after the lease is acquired. `cli.py run --browser URL`.
- `supervisor.py` — initial supervisor for Muse (API + JSON-lines CLI).
- `playbook.py` — `captcha_required` joins the built-in sensitive safety net.
- `test_browser_adapter.py` (40, real Chromium), `test_supervisor.py` (19),
  `test_daemon.py` (43 total). `bench_browser.py`.

Stages 5–6 (20 Dec 2026, Android):
- `perception.py` — added CellGrid diff, decorative-area DynamicMask,
  TimeDebouncer; sparse OCR, not every frame.
- `skeleton.py`, `habit.py`, `navigator.py`, `android_flow.py`,
  `scrcpy_stream.py`, `android_live.py`, `android_adapter.py`,
  `confusion_atlas.py`, `profiles/` — see the Android summary above.
- `test_android_adapter.py` (21), `test_android_flow.py` (14),
  `test_android_live.py` (3), `test_frame_flow.py` (8),
  `test_scrcpy_stream.py` (10), `test_skeleton_habit_navigator.py` (17),
  `test_attention.py` (4).

## BrowserAdapter: what the tests prove (real headless Chromium, loopback fixture)

Effects are verified from the fixture server side (pages requested, click/
input events reported by the page), not from the adapter's claims. Every test
checks that the Chromium process and temporary profile are gone after close.

| Scenario (fixture variant) | Result |
|---|---|
| 7-step flow blank → home → form_empty → form_filled → loading → review → done | `goal`; the server sees home, form, loading, review, done; clicks start/next/confirm; one 12-character input |
| DOM popup `role=dialog` on entering the form (`popup`) | interrupt `popup_notice` → click `#notice-close` → `goal` |
| `alert()` when review loads (`jsalert`) | state `js_dialog` → `Page.handleJavaScriptDialog` → `goal` |
| Password field / `cc-number` card / CAPTCHA marker | `sensitive` (`login_required` / `payment_required` / `captcha_required`), `available_actions=()`, confirm/login never clicked |
| Password field in a same-origin iframe (`iframe_login`), in an open shadow root (`shadow_login`), custom `type=text` password + `-webkit-text-security` (`textsec_login`) | `sensitive` `login_required`, confirm never clicked (before the stage-4 review: all three slipped through to `goal`) |
| `sandbox` iframe (opaque origin) containing a password field (`xframe`) | `unknown_state`, facts.error `opaque_frame`, confirm not clicked (a frame whose contents cannot be inspected is never assumed safe) |
| Secret text in `contenteditable` / `role=textbox` (`editable`) | does not appear in facts; the element is reported with `type` only |
| Page tries fetch/img/iframe/WebSocket to another loopback port (`probe`, canary with a positive control) | 0 connections to the canary (LNA) |
| Missing button / two `#next` elements / transparent layer covering the button | `act_failed` `element_missing` / `element_ambiguous` / `element_covered`, no click |
| Page matches two state_rules (`ambistate`) | `unknown_state`, facts.error `ambiguous` |
| Page content changes between observe and act (`race`) | act rejected with no effect, no input event |
| Popup appears between observe and act (`popup_late`) | rejected `state_changed` (now `popup_notice`); even with rule_state `popup_notice`, actions on elements outside the dialog are rejected `dialog_blocks` |
| JS dialog open, then a DOM click is requested | rejected without a click; the dialog closes only with rule_state `js_dialog` |
| Server does not answer navigation (`hang`) | `unknown_state`, facts.error `navigating`, < 6 s |
| Page script spins forever (`busy`) | `unknown_state`, facts.error `timeout`; close() < 5 s |
| Connection dropped by the server (`navfail`) / moves to an external origin (`offsite`) | `unknown_state` (`navigation_error`), no external request |
| Action outside the allowlist / foreign name | rejected, CDP call count does not increase |
| Navigation URL outside the allowlist, `javascript:`, `file:`, `data:`, credentials in the URL, another port, `chrome://` | rejected at construction, Chromium never starts |
| Unsafe configuration (non-loopback origin, remote without sandbox, foreign key, foreign kind, multi-line text, dialog `accept: true` without `message_contains`) | `ValueError` |
| `type` into a sensitively named field (`#email`) | rejected `sensitive_field`, no input |
| facts after typing | no input value; URL without query |
| Contract | seq +1 per observe (including failures/after close), captured_at never goes backwards and stays within the call window, sent_at within the act window, observe after act = causal evidence |
| Chromium process group killed from outside / `Page.crash` | `unknown` (`browser_exited`/`connection` / `target_crashed`), act rejected, kernel escalates |
| close() twice, from another thread while observe is stuck (adapter timeout 5 s) | thread returns < 4 s, process + profile gone |
| Chromium missing / exits immediately | `BrowserStartError`, temporary directory cleaned up |
| Chromium process | no TCP LISTEN socket (with a positive control for the detector), `--remote-debugging-pipe`, no `DevToolsActivePort` |
| Root daemon | all Chromium processes run as uid `DEFAULT_BROWSER_UID` (61001), without `--no-sandbox`, renderer in a sandbox pid namespace with an extra seccomp-bpf filter; uid 0 / 65534 / the Chromium binary owner are rejected |
| Downloads | no file written into the profile; positive control: after `allow`, the same file is detected (this build's default behavior SAVES to `home/Downloads`) |
| Adapter parent process SIGKILLed (no close) | Chromium exits on its own < 5 s (pipe EOF); `sweep_stale_profiles()` does not touch profiles whose owner is alive, deletes orphans |

Via the daemon (`test_daemon.TestBrowserDaemon`): `cli.py run --browser` → goal
with an `adapter_started` event, target `browser:fixture_web:127.0.0.1:<port>`;
login variant → `sensitive` escalation, target held (409) until resolve,
confirm never clicked; 15 invalid specs (foreign key, state_rules/actions from
the client, unknown profile, `localhost`, non-loopback, https, no port, query,
credentials, path outside the profile, timeout_s > 1.5) → 400 with no lease
and no Chromium process. `test_daemon.TestRestart`: daemon SIGKILLed while a
browser run is in progress → Chromium exits on its own, restart sweeps orphan
profiles (`browser_profiles_swept` event) and marks the run aborted.
`TestShutdownAdapterBerat`: shutdown closes an adapter whose run thread is
still in `start()` (previously Chromium could outlive the daemon).

### Chromium flags (reason for each)

| Flag | Reason |
|---|---|
| `--headless=new`, `--user-data-dir=<tmp>/data/profile`, `--disk-cache-dir=<tmp>/data/cache` | headless, fresh isolated profile per adapter |
| `--remote-debugging-pipe` | DevTools WITHOUT a TCP port: fd 3/4 = one end of a Unix socketpair owned by the adapter (mapped by a Python `-I -S` trampoline after fork/exec, without `preexec_fn`). Other processes and the page have no path to DevTools; parent dies → EOF → Chromium exits |
| (no `--no-sandbox`) | the root daemon runs Chromium as a dedicated account-less uid (`DEFAULT_BROWSER_UID` = 61001, `Popen(user=, group=, extra_groups=[])`), so the namespace sandbox + seccomp-bpf are active. NOT `nobody`: in some environments the Chromium binary is owned by nobody. `--no-sandbox` only when explicitly requested (`no_sandbox=True`) and never combined with `allow_remote`. If the sandbox cannot run, start FAILS (it does not silently fall back to `--no-sandbox`) |
| `--hatch-webgl-allowed-domains-file/-sha256` | this Muse Browser build refuses to start without a WebGL domain policy; the adapter supplies an EMPTY list (WebGL denied on every domain) |
| `--ip-address-space-overrides=<host:port>=public` | this build applies Local Network Access to top-level navigation so loopback is rejected (`ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS`), even from about:blank; disabling the LNA feature has no effect. Only the allowlisted origin's host:port is marked; other loopback ports stay LNA-protected |
| `--proxy-server=http://127.0.0.1:9` | second layer: all non-loopback traffic goes to a dead port (loopback is auto-bypassed) |
| `--disable-extensions --disable-component-update --disable-background-networking --disable-sync --disable-default-apps --no-first-run --no-default-browser-check --disable-crash-reporter --disable-breakpad` | no background traffic/extensions/crash reports |
| `--password-store=basic` | do not touch the OS keyring |
| `--window-size=1280,800` | deterministic viewport for covered-element checks |

The Chromium process env is minimal (PATH, LANG, HOME/XDG/TMPDIR in the
temporary directory); the daemon env is not inherited. System
`/etc/.../policies` are not modified. Temporary directory: the outer part is
daemon-owned (0711, contains `owner.json`, `chrome.log`, the WebGL policy),
`data/` is owned by the browser uid (0700). Downloads are denied via
`Browser.setDownloadBehavior` (failure = start failure).

### supervisor.py (Muse)

    python3 supervisor.py --socket S run browser-job.json --browser http://127.0.0.1:<n>/ --decide-stdin
    # stdout JSON-lines: run_started, summary, decision_request {escalation: packet}
    # stdin  one line: {"escalation_id": "esc-…", "decision": "abort"|"handled", "note": "…"}
    # stdout: resolved | decision_rejected (escalation stays open)
    python3 supervisor.py --socket S pending | show ESC_ID
    python3 supervisor.py --socket S decide ESC_ID --decision abort --note "…" [--expect-code sensitive]
    python3 supervisor.py --socket S decide --decision-file decision.json

How Muse uses it: start a run via `run` (or `follow RUN_ID` for an existing
run); the supervisor stops on its own at goal (exit 0) or escalation (exit 3,
packet in `summary.escalation`). Muse reads the packet (code, state, reason,
filtered last observation, transitions, last action), decides, then sends an
explicit decision via stdin / file / `decide`. A decision must name the exact
`escalation_id`; `handled` requires a note; decisions for another escalation /
one already resolved / a different code (`--expect-code`) are rejected (exit 7
or `decision_rejected`). The supervisor never resolves on its own, never
retries, and never starts a new run — that is Muse's decision. The decision
file must be a regular file owned by this uid, not a symlink, not group/other
writable, ≤ 4 KiB. For sensitive states, the decision still belongs to the
user; the supervisor never enters credentials.

Proven in `test_supervisor.py`: goal summary (run_started…run_finished events,
JSON-able), a sensitive escalation stays open after follow + pending with the
target held, no `escalation_resolved` in the log without a decision; strict
decision parsing (9 malformed forms); explicit abort/handled; a mismatched
code is rejected without resolving; stdin EOF / wrong id / 0666 file / symlink
/ missing file → no resolve; a real subprocess loop (packet → stdin answer →
resolved, exit 5); follow deadline exhausted → `timeout`; a real browser loop:
login variant → `login_required` packet → explicit abort.

## Daemon: what the tests prove

| Behavior | Evidence (test_daemon.py) |
|---|---|
| Socket 0600, parent dir 0700, log 0600; a world-writable parent dir is rejected | `TestSocket` |
| Stale socket replaced, non-socket file not overwritten, a second daemon (same socket/state dir) rejected | `TestSocket` |
| Playbook outside the playbook-root / not .json / mismatched capabilities / unknown adapter / foreign key / duplicate JSON keys / body > 64 KiB → 400/413, no lease left behind | `TestValidasi` |
| Live kernel events: `run_started` → `kernel` (start…finish) → `run_finished`, all with run_id + playbook sha256 | `TestRun` |
| Long-poll returns when an event arrives (not after the full wait); empty after the wait; incremental cursor without gaps; cursor ahead of head; truncated ring → `truncated` | `TestEvents` |
| JSONL seq 1..N with no holes, contents identical to /events | `TestEvents` |
| One active run per target (409), other targets in parallel, flock rejects a second daemon sharing the lease-dir | `TestLease` |
| A target from an escalated run is held until resolve | `TestLease`, `TestRestart` |
| Stop: run stops < 1 s, status `stopped`, lease released; stopping a finished run → 409 | `TestStop` |
| Shutdown: active run stopped and recorded, socket removed, `daemon_stopped` last | `TestStop` |
| Resolve abort/handled, twice → 409, malformed body → 400 | `TestEskalasi` |
| SIGKILL while a run is in progress → restart: run `aborted/daemon_restart`, escalation opened, target held, NO new kernel events for that run, seq continues, old log stays a prefix (append-only), truncated lines skipped + recorded | `TestRestart` |
| SIGTERM → exit 0, socket gone, restart without abort | `TestRestart` |
| Real HTTP fixture and CLI fixture adapters via the daemon → goal; login_required → sensitive, submit never sent | `TestAdapterNyata` |
| cli.py subprocess: full flow, exit codes 0/1/2/3 | `TestCliTool` |

## CliJsonAdapter: what the tests prove (real subprocesses)

| Scenario | Result |
|---|---|
| Smooth path (http-job playbook reused) | `goal`, 3 actions applied, every action carries `--if-state` |
| Shell-string argv / relative / not executable / NUL / weird action name | rejected at construction |
| Action outside the allowlist, rule_state with weird characters | rejected **without spawning a process** |
| Prerequisite fails (exit 3) | `ok=False` "rejected with no effect", state unchanged |
| Status hangs 20 s, timeout 0.3 s | `unknown(timeout)` < 1 s; run → `unknown_state` (not `wedged`) |
| Grandchild process holds the pipe | whole group killed, grandchild verified dead |
| Action hangs | `ok=False` "effect unknown" < 1 s |
| Exit ≠ 0, malformed JSON, 500 KB output, missing state file | `unknown` with code `exit_status`/`bad_json`/`too_large` |
| confidence 0.5 / stale 5 s snapshot | `low_confidence` / `stale`, no action |
| login_required | `sensitive`, `submit` never executed |
| Action with no effect | `no_transition` after 1 retry |
| Status seq goes backwards (environment reset) | one `server_seq_regressed`, then recovers |
| Daemon env contains secret variables | not visible to the child process (minimal + explicit env) |
| facts `session_token`/`password`, stderr | filtered / stderr never enters the detail |
| `close()` while a command is running; stuck beyond the kernel limit | process killed < 1 s; `wedged`, then recovers after close |

## Invariant fuzz (test_fuzz.py)

Random valid playbooks (1–5 chained states, wait rules, retries, double
expect, popup interrupts) × random environments with faults (action with no
effect/wrong/to an unknown state/sensitive, act failure/exception/defective
sent_at, unknown/low-confidence/frozen observation/lag above the stale
threshold/exception/defective, random popups, overly slow waits), FakeClock.
The environment doubles as an oracle checking every `act()` as it happens.
Invariants I1–I10 (module docstring): never act on a stale / low-confidence /
unknown / sensitive observation or a rule_state that is not the observed
state; actions are always members of the rule and the allowlist; action count
≤ the limit; always goal/escalation within the deadline; goal only with fresh
causal evidence.

- Default 5000 cases (~5 s); `FUZZ_RUNS`, `FUZZ_SEED` are configurable, the
  failing case's seed is printed. During development: 3 × 20,000 cases (seeds
  20261219, 1, 777) → 0 violations; outcome spread ~17% goal, the rest spread
  across 18 escalation codes.
- The oracle is not empty: mutant kernels that ignore confidence or ignore
  staleness are caught (I3 / I4). Stream freezing alone turned out to already
  be held back by causality (`no_post_action_observation`), so a lag >
  stale-threshold fault was added so the stale mutant can be caught.

## Benchmark numbers (summary; full details in BENCHMARK.md)

Development machine (4 vCPU AMD EPYC, Python 3.12.3), 19 Dec 2026, local fixtures only:

| Metric | p50 | p95 | p99 |
|---|---|---|---|
| Kernel overhead per step (act→act, instant transition) | 0.17 ms | 0.30 ms | 0.52 ms |
| captured_at → act decision: sim / HTTP / CLI | 0.09 / 0.28 / 52 ms | 0.17 / 0.35 / 54 ms | 0.28 / 0.42 / 56 ms |
| Confirmed action transition → new state observed: HTTP / CLI | 0.89 / 52 ms | 1.03 / 54 ms | 1.12 / 56 ms |
| Escalation: sensitive observation → event received by the long-poll client | 1.8 ms | 2.4 ms | 3.0 ms |
| GET /status RTT (Unix socket) | 0.53 ms | 0.76 ms | 1.18 ms |
| JSONL event append without / with fsync (overlayfs) | 0.014 / 20 ms | 0.019 / 24 ms | 0.031 / 26 ms |
| Perception: 300×80 ROI fingerprint from 1080p / classify 160×120 | 1.3 / 2.5 ms | 1.4 / 2.9 ms | 1.6 / 3.0 ms |

BrowserAdapter (`python3 bench_browser.py`, same machine, 19 Dec 2026,
local headless Chromium + loopback fixture_web — NOT a real site):

| Metric | n | p50 | p95 | max |
|---|---|---|---|---|
| Start Chromium + connect CDP (pipe, uid 61001, sandbox) | 11 | 528 ms | 561 ms | 561 ms |
| `observe()` steady state (DOM snapshot + classification) | 300 | 2.45 ms | 2.79 ms | 5.3 ms |
| act `type` → new state observed | 10 | 10.1 ms | 50.9 ms | 50.9 ms |
| Full browser-job run, 7 steps (including the fixture's 0.3 s loading) | 5 | 777 ms | 787 ms | 787 ms |

The first observe after navigation is more expensive (~50–100 ms: new
isolated world + snapshot script compilation). Measured during review: pipe
vs TCP port makes no difference (~0.38 s both, root); the sandbox adds ~40 ms.
A non-root uid without a copy of the fontconfig cache adds ~1.4 s per start
(the 0660 root system cache is unreadable, so it is rebuilt) — which is why
the system cache is copied into the run's cache directory. Observe is
slightly more expensive than before the review (+~0.5 ms) because of the
shadow root/iframe traversal for sensitive signals.

Real-device check (26 Dec 2026; Redmi 13C/Android 13/MIUI, Muse Bridge
0.2.5, Android Settings only, VM → Tailscale CONNECT proxy → local forwarder
→ Wireless debugging, daemon via `adb reverse`): ADB shell echo median
640 ms (n=10), daemon ping 714 ms (n=10), layout/state 708 ms with a
3,595-byte payload (n=10), daemon JPEG 540×1200 median 1,297 ms at about
69 KB (n=5), versus full PNG screenshot median 29.7 s via `exec-out` and
10.1 s via `screencap` + `adb pull` at about 1.524 MB (n=3 each). A local
three-action plan (tap text + wait + Back) returned in median 753 ms (n=3).
The dominant cost was the roughly 0.64–0.71 s remote-path round trip, not
payload size; local plans/batches and layout/event/small-JPEG capture avoid
paying that round trip and full-frame transfer per step. One affirmation
succeeded with 471 ms local `running`→`executed`; other programmed attempts
timed out after the rail auto-collapsed. Recording captured 23 events,
Shadow returned "Would run" (ACT 0.89), and two storyboard runs escalated
safely without blind taps. This is one device/path, not a speed guarantee
for other phones, networks, apps, or games. Full table and limits:
BENCHMARK.md §6.

Measured max kernel overhead 32 ms (scheduler/GC tail; visible in
BENCHMARK.md). The CLI is dominated by Python interpreter spawn (~50 ms per
command). `--fsync` adds ~20 ms per event on this filesystem, noticeably
slowing the kernel loop — off by default.

## What the kernel enforces (stage 1, each with a test)

| Behavior | Escalation code |
|---|---|
| Stale observation (at start, during verification, and before sending an action) | `stale` |
| Causality: transition evidence must have `captured_at >= sent_at` | `no_post_action_observation`, `race_before_act` |
| Unknown state / low confidence (optional `unknown_grace_s`) | `unknown_state`, `low_confidence` |
| Sensitive state (playbook + built-in), whatever its confidence | `sensitive` |
| Known state but not in `expect` | `unexpected_state` |
| observe/act stuck (thread, real time) → executor locked until it recovers | `wedged` |
| Adapter exception / `ok=False` / defective ActResult | `observe_error`, `act_error`, `act_failed`, `bad_act_result` |
| Defective observation: type, future, seq/captured_at going backwards | `bad_observation` |
| Retry only `retry_safe`, only when proven unchanged | `no_transition` |
| Wait rules, deadline, `max_steps`, `max_visits`, nested interrupts | `wait_exceeded`, `deadline`, `max_steps`, `max_visits`, `interrupt_depth` |

## HttpJsonAdapter: behavior proven by tests (real subprocesses)

| Scenario (fixture fault) | Result |
|---|---|
| Smooth path | `goal`; the server receives 3 sequential actions, each with `if_state` |
| Transient `loading` 0.3 s / 0 s (missed between polls) | `goal` both ways (`expect` home = loading **or** wizard_details) |
| 150 ms latency | the server's `age_s` is subtracted: `captured_at <= t_received - 0.14` |
| Popup on entering the wizard | interrupt handled (`dismiss_popup`), then `goal` |
| State changes between observe and act | server rejects 409 because of `if_state`; no effect |
| Persistent HTTP 500 / 3× with `unknown_grace_s=1` | `unknown_state` with no action / tolerated → `goal` |
| HTTP 500 on the action | `act_failed` |
| `/state` hangs, adapter timeout 0.3 s < kernel 1 s | `unknown_state` (`error=timeout`) in < 0.9 s |
| `/state` hangs, adapter timeout 5 s > kernel 0.3 s | `wedged`; `close()` cuts the socket, thread returns < 1 s, next run `recovers` |
| `/actions` hangs | `act_failed`, text "effect unknown" |
| Server killed / port with no listener / connection dropped | `unknown` `error=connection`; `act` → "not sent" |
| Stale 5 s snapshot (honest age) | `stale`, no action |
| Malformed JSON, defective payload, confidence 0.5 | `unknown_state` / `low_confidence` |
| `login_required` appears | `sensitive`, `available_actions=()`, `submit` never sent |
| Action accepted with no effect | `no_transition` after 1 retry (`retry_safe`) |
| Action outside the adapter allowlist / foreign name | rejected **without a network request** |
| facts containing `session_token`/`password` | replaced with `<filtered>` |
| Contract | seq increases on every call (including failures), `captured_at` never goes backwards, older snapshot → `out_of_order`, server seq going backwards → `server_seq_regressed` once then recovers, `close()` idempotent, non-loopback/https/credentials in URL/header injection rejected |

`captured_at`/`sent_at` decisions (full reasoning in the `http_adapter.py`
docstring):
- `captured_at = t_received − age_s`. Residual error = response transit time
  in the "too fresh" direction (sub-ms on loopback).
- `sent_at` = when the POST response is received (the action is certainly
  already applied), not when the first byte is sent. Slower, but safe for causality.
- If the server sends `seq` in `/state` and in the action response, causality
  is corrected exactly via the version number, independent of clocks.

`bench_http.py` numbers (development machine, loopback, 19 Dec 2026):
`observe()` p50 0.63 ms / p95 ~0.9 ms; full http-job run (3 actions, fixture
timer 0) p50 ~7 ms. This is kernel+HTTP overhead against a local fixture, NOT
a real application/device benchmark.

## Perception: what the tests prove (synthetic 160×120 frames)

- The classifier is correct on 3 screens × 15 seeds of ±4 noise with minimum
  confidence ≥ 0.85 (measured 0.986). Outside the tests: ±6/±8/±12 noise →
  confidence drops to 0.8/0.7/0.5 without a single mislabel (it becomes
  `low_confidence` in the kernel, not a wrong action).
- Negative examples → `unknown` (confidence 0): random noise, flat gray,
  inverted screen, screen without the key element, one ROI changed,
  brightness +30, changed resolution (without exceptions).
- Two near-identical templates → `unknown` "ambiguous"; a close runner-up →
  confidence < 0.85.
- Debouncer: a new state only after K identical frames; during a transition
  it reports `unknown` (not the old state); flicker never stabilizes.
- Two adjustments from measurement: a std dead zone (`std_deadband=3`) for
  flat ROIs, and a dHash threshold (`hash_threshold=2`) so tied cells do not
  flip bits because of rounding noise.

## Honest limits

- Kernel: a `do` containing several actions is sent without verification
  between them; observe/act time limits use real time; a stuck thread is
  only isolated, not killed.
- HTTP: only http:// loopback (remote needs `allow_remote=True`), no
  TLS/keep-alive/redirect/transport retry. The adapter `timeout_s` must be
  set smaller than the playbook `observe_timeout_s`/`act_timeout_s`;
  otherwise the result is `wedged`, not `unknown`. `ActResult` only has a
  binary `ok`: "may already have been applied" is reported as `ok=False` +
  text; the kernel does not distinguish it yet. A server lying about `age_s`
  or `seq` cannot be detected. A popup appearing exactly between observe and
  act makes the action rejected 409 → `act_failed` escalation (safe, but not
  yet handled as an interrupt).
- Fixture: one synthetic server, not a real application.
- Perception: pure Python, connected to the Android frame pipe; for other
  adapters there is no frame source yet. Only fixed-layout screens with a
  reference frame; no OCR, shifting template matching, or scale/brightness
  invariance. Measured cost at 1080p: P6→gray parse ~380 ms, full-frame diff
  ~170 ms, full-frame dHash ~14 ms, 300×80 ROI fingerprint ~1.4 ms. Work on
  ROIs; an optional numpy path can be added later.
- Daemon (stage 3): the log is not rotated and is read in full on restart;
  no fsync by default (survives process crashes, not necessarily power
  loss), `--fsync` ~20 ms per event. Access control is only "same uid"
  (SO_PEERCRED, Linux). There is no resume: resolve only records the
  decision and releases the target. Target identity is string-based
  (`localhost` ≠ `127.0.0.1`). The HTTP preset accepts any loopback base_url
  from the client. The adapter registry stays in code (sim, http fixture_job,
  cli fixture_job). The `on_event` hook is synchronous: every kernel event
  waits for one log append.
- CLI adapter: one process per observation (~50 ms with the Python
  interpreter) — not suitable for fast polling. `captured_at` is
  conservative (at spawn time).
- Fuzz: synthetic environment + FakeClock; stuck/hang paths are tested
  separately with real time. Oracle I4 checks the last observation returned
  by the adapter (the same as the decision basis in the current kernel).
- Browser (stage 4): what is proven is ONLY local headless Chromium against
  a synthetic loopback fixture. Not yet tested on real sites, logins,
  accounts, cross-origin iframes, shadow DOM, heavy SPAs, downloads, or new
  tabs/windows (window.open is not tracked; only the first page target is
  controlled). Click/type go through the DOM in an isolated world
  (isTrusted=false, no user activation) for check+act atomicity; sites that
  demand trusted events are not supported yet. Accessible names are an ARIA
  approximation, not full accessible-name computation; the CDP accessibility
  tree is not used yet. Sensitive detection is marker-based (password/
  autocomplete/masked-text fields, card/password/OTP field-name patterns,
  CAPTCHA markers/text, dialog message keywords) in the document, open
  shadow roots, and same-origin iframes: closed shadow roots, canvas, text
  images, or pages that disguise every marker are not detected; actions that
  semantically pay/delete with no field at all can only be prevented via the
  playbook. Field-name heuristics can be too broad (more escalations, not
  fewer). A visible frame that cannot be read (cross-origin, sandbox, error)
  is always `unknown(opaque_frame)`: deliberately strict, it will block real
  sites with ad/embed iframes until there is a per-frame policy.
- Browser: the sandbox is active with a dedicated uid (61001) — a renderer
  exploit is now confined by the sandbox + a file-less uid, not root.
  Remaining limits: the browser process (not the renderer) is not sandboxed;
  all adapters share that uid (a sandbox escape could disturb/kill another
  run's Chromium and could leave processes that do not name the profile
  directory — kill() only sweeps the process group + processes naming the
  directory); the uid is chosen by convention, not created (no useradd), so
  the admin must ensure that uid is unused. The sandbox is verified only in
  the development environment (userns inside a container); hosts with
  AppArmor-restricted userns will fail to start.
- Browser: `allow_remote` is not useful yet: the blackhole proxy blocks all
  non-loopback traffic, including an allowed remote origin (deliberate; real
  sites are not supported yet).
- Browser: navigate = prerequisite check then `Page.navigate` (two steps,
  not atomic). While a cross-document navigation is pending, Chromium holds
  DevTools messages to the renderer, so the state is reported
  `unknown(navigating)`; a stuck navigation ends in escalation, not an
  observation of the old page. An action held by a JS dialog is rejected by
  the script itself after a wall-clock deadline (assumption: the wall clock
  does not jump backwards). One Chromium process per run (~0.53 s measured
  start, hundreds of MB of RAM); on this 8 GB VM the tests run one browser
  at a time.
- Daemon: the browser preset accepts any loopback port from the client (same
  as the HTTP preset); lease per origin. The supervisor has no authentication
  beyond same-uid, and does not store decision history beyond the daemon log.
- Android: what is proven is phases A–D above on one device and one example
  application profile, in supervised sessions. NOT proven: unsupervised
  daily routines, combat/3D, other applications without their own
  profile+atlas, and multi-hour endurance. The habit fast-path is not active
  yet. Example atlas/skeleton are not included.
- There is no desktop adapter or game-specific adapter yet; games only go
  through the generic Android path + profiles. No combat/3D reflexes.
- The daemon scheduler does not yet have full priority, backpressure, and
  three-level deadline/cancel; admission control + a bounded queue are still
  planned (see ARCHITECTURE.md). Exactly-once external effects are not
  promised; restart does not auto-resume.
- There is no playbook registry yet (versions/permissions/failure history).

## Muse Bridge lessons (26 Dec 2026)

`bridge_policy.py` + `policy_vectors/bridge_policy.json` carry the
contract learned from Muse Bridge device tests 0.2.0-0.2.5, with
enforcement points in this repository: `run_uiautomator_dump` is the
only real dump path and always passes `DumpGate`;
`android_live.MappingSession` exposes it as `probe_uiautomator`;
`AndroidAdapter.act` uses the shared action gate and kill switch; and
`daemon.EventLog.append` redacts structured notifications/diagnosis at
the write boundary. The Android Bridge app lives in another repository,
so this is a contract + golden vectors for it, not a claim that Python
here enforces that app.

- Affirmation is the default path: an option carries its local
  plan/batch, context, risk, screen requirement, and expiry. Timeout
  means no action; late/duplicate answers never execute; executable results pass through
  `running -> executed/failed` and prompts can end
  `answered/timed_out` without running (plus
  `answered_late`, `refused_no_effect`, `failed_unknown_effect`,
  `cancelled`) and can be emitted to a persistent event sink
  (`bridge_policy.event_log_sink` adapts the ledger to daemon
  `EventLog.append`). A record
  left `running` after restart recovers as `failed_unknown_effect`.
- Recording is continuous/batch with honest labels: Recording, Paused
  by automation, Paused by you, Accessibility restarting, Stopped.
  Priority is kill switch > restarting > user pause > automation
  pause; stale/contradictory signals fall to Stopped, never Recording.
- `uiautomator dump` is an intervention, not passive observation: only
  an initial native probe, never per-hop verification, and refused
  while recording, an accessibility session, or an important action is
  active. One caller-declared foreground generation gets at most one probe, with a
  cooldown and a timestamped intervention record. Evidence scope: one
  Redmi 13C/MIUI device on 26 Dec 2026; idle 5 minutes without dump
  had no accessibility unbind, while three controlled dumps each
  caused unbind/reconnect in about 1.7-2.7 seconds.
- Shadow reports `shadow_would_act`/`shadow_no_act`, never `executed`,
  and must not feed habit/fast-path learning. A wrong screen escalates
  without a blind tap. Screen-dependent actions need strong evidence;
  global Back/Home are exempt from screen evidence only, not from the
  kill switch.
- Full notification dumps are forbidden without allowlist filtering/
  redaction. Prefer layout/event/small JPEG; a full screenshot is an
  explicit opt-in keyframe with a recorded reason. Diagnosis uses an
  allowlist schema (generation/cause/gap), without screen content,
  tokens, or non-allowlist package names.
