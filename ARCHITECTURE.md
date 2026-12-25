**English** | [Bahasa Indonesia](ARSITEKTUR.md)

# A global live intermediary for Muse

## Goal

To reduce the delay between Muse's actions in interactive work whose
state keeps changing: games, browsers, desktops, Android apps, web
panels, and other processes that require sequential observation and
action.

The intermediary is not a third-party AI and not a replacement for
Muse. It is a local program that runs continuously, holds the latest
state, executes deterministic steps, and escalates new situations to
Muse.

## Division of roles

- **user**: sets the goal, the boundaries, and the important decisions.
- **Muse**: supervisor. Understands the context, chooses the strategy,
  creates or updates playbooks, handles exceptions, and reports results.
- **Local intermediary**: operator/reflex. Observes state, waits for
  conditions, executes already-approved actions, verifies transitions,
  and stops when the state is unknown.

## Components

### 1. Environment adapters

Each environment provides observation and action through the same
interface:

- Android: ADB + scrcpy, UIAutomator, tap/swipe/key input.
- Browser: DOM, accessibility tree, screenshot, click/type/navigate.
- Desktop: screenshot/stream, keyboard/mouse, accessibility API.
- API/CLI: structured status and direct commands.
- Game stream: video frames, template/OCR, virtual
  keyboard/mouse/gamepad.

Adapters make no high-level decisions. They only report state and
execute atomic actions.

### 2. Live state store

The intermediary stores:

- the latest observation with its timestamp;
- the last valid frame/DOM/status;
- the current semantic state and its confidence level;
- the last action, its time, and its verification result;
- a short transition history;
- stale, loading, error, or disconnected status.

Muse reads a summary of this state instead of waiting for a raw
screenshot for every small step.

### 3. Local perception

A fast layer for recognizing already-known situations:

- frame hash/diff to detect changes;
- template matching and color for buttons/icons;
- OCR for important text;
- DOM/accessibility tree where available;
- detectors for loading, popups, errors, and completion screens;
- a small local vision model only where deterministic rules are not
  enough.

The result is a semantic state, for example `app_home`,
`app_title`, `login_required`, or `unknown_popup`.

### 4. Playbook/state machine

A playbook is a structured set of rules, not a free-form prompt:

```yaml
state: app_title
when:
  template: ketuk_untuk_melanjutkan
  confidence: ">= 0.90"
actions:
  - tap_center
expect:
  any_state: [loading, in_game_popup, main_menu]
timeout_seconds: 45
on_unknown: escalate_to_claude
```

Every transition must have:

- state preconditions;
- allowed actions;
- expected resulting states;
- a timeout;
- a retry limit;
- stop/escalation conditions.

### 5. Executor and watchdog

The executor runs the observe-act-verify loop without waiting for Muse
on steps that are already known. The watchdog stops the loop when:

- the observation is stale beyond the time limit;
- the state does not change after an action;
- a new state is unknown;
- a login, payment, CAPTCHA, or important choice appears;
- the connection drops;
- retries exceed the limit;
- the next action is outside the permissions/playbook.

### 6. Escalation channel to Muse

When it stops, the intermediary sends a compact context package:

- the goal and the playbook that was running;
- the last state and its timestamp;
- the latest observation/frame;
- the last action and its result;
- the available action options;
- the reason for escalation.

Muse decides the next step, and can then update the playbook so the
same situation is handled locally next time.

## Form of the program

A realistic initial form is a local daemon, for example in Python or
Rust, with:

- a persistent process;
- a local HTTP/WebSocket API or Unix socket;
- an adapter per environment;
- YAML/JSON playbook files;
- a transition log and failure screenshots;
- a CLI to start, stop, check status, and run playbooks.

A third-party AI is not required. A small local model can be added as
extra perception, but the core of the intermediary is a deterministic
program.

## Build stages

1. **Minimal kernel**: daemon, state store, event log, status/action
   API, watchdog, and one adapter.
2. **Android/scrcpy adapter**: latest-frame, tap/swipe/key,
   template/OCR, an example app playbook for testing.
3. **Browser adapter**: DOM/accessibility state and sequential web
   actions.
4. **Desktop/API adapters**: state and actions from other applications.
5. **Playbook registry**: versions, permissions, retry limits, and
   failure history.
6. **Supervisor loop**: Muse reads events/escalations and updates
   playbooks without being present at every small step.

## Limits that do not go away

- The intermediary does not magically give Muse human reflexes or
  real-time game understanding.
- Complex combat, 3D navigation, and unmapped states still require
  Muse's observation and decisions, or a dedicated playbook.
- A wrong playbook can repeat mistakes faster; that is why state
  verification, timeouts, limited retries, and escalation are mandatory.
- Sensitive actions still require the user's permission within the
  task's boundaries.

## Conclusion

This is worth building in stages as global Muse infrastructure, not as
a one-off script for a single game. Its greatest value appears in
repetitive, interactive tasks: Muse sets the direction, the
intermediary keeps the live rhythm, and the user is involved only in
decisions that truly matter.

---

## Implementation status (19 Dec 2026, stage 3)

The section above is the vision. This section records what has ALREADY
been built and the decisions taken, with evidence in tests/benchmarks.

### Layers that exist

```
Muse / user ── cli.py ──┐
                          │  HTTP/JSON over a Unix socket (0600, SO_PEERCRED same uid)
                    daemon.py ── events.jsonl (append-only, global seq) + ring buffer
                          │      lease per target (memory + flock), fixed adapter registry
                    kernel.Executor (one per run, own thread, on_event -> live log)
                          │
        ┌─────────────────┼──────────────────┐
  SimulatedAdapter   HttpJsonAdapter     CliJsonAdapter        perception.py
  (adapters.py)      (http_adapter.py)   (cli_adapter.py)      (not yet connected)
                     fixture_server.py   fixture_cli.py
```

### Stage 3 decisions and their reasons

1. **Unix socket, not TCP.** There is no port other processes can reach
   over the network; file permissions (0600, the parent directory must
   be owned by this uid and not writable by others) + SO_PEERCRED are
   the access control. chmod happens before `listen()`, so there is no
   window in which the socket can be connected to with loose
   permissions.
2. **Clients never send argv, free-form URLs, or action payloads.**
   `POST /runs` only chooses from a fixed adapter registry (`sim`,
   `http` with action presets, `cli` with profiles). A playbook must
   live under the playbook-root and is hashed from the same bytes that
   are parsed. Adding a real adapter = a reviewed code change, not
   runtime configuration.
3. **The event log = the source of truth.** Every event carries a
   global seq, run_id, and the playbook's sha256; status events
   (run_started/finished, escalation_opened/resolved, run_aborted)
   carry the complete record, so a restart only needs to replay the
   log. The ring buffer is only for fast long-polling; a client that
   falls behind gets `truncated: true`.
4. **A restart never resumes a run.** A run recorded as `running` is
   marked `aborted/daemon_restart` and an escalation is opened. Reason:
   the daemon does not know whether the last action was already
   applied; resuming would mean guessing.
5. **An escalation holds the target.** The lease moves from the run to
   the escalation with no gap; a new run on that target is rejected
   with 409 until the supervisor resolves it. This prevents a
   supervisor loop from automatically "trying again" on a
   sensitive/unknown state. Resolving resumes nothing (the kernel has
   no resume); `abort=true` marks the run `aborted`, `abort=false`
   records "handled". Both release the target.
6. **One active run per target** is enforced in two layers: an
   in-memory table (fast, clear messages) and a per-target `flock` in
   the lease-dir (protecting against a second daemon sharing the
   lease-dir). One daemon per state-dir is also flock-locked.
7. **The kernel event hook (`on_event`) is synchronous on the run
   thread.** An event reaches the log and long-poll clients BEFORE the
   kernel takes its next step. The cost is one log append per event
   (measured in BENCHMARK.md); exceptions in the observer are swallowed
   so they cannot change the course of the run.
8. **CLI adapter:** fixed argv without a shell, absolute argv[0],
   minimal env (the daemon's env is not inherited), timeouts kill the
   whole process group (including grandchildren holding pipes), output
   limits, stderr never enters the escalation package. `captured_at` =
   when the status process is spawned (a conservative lower bound),
   `sent_at` = when the action process exits.

### Evidence

- `test_daemon.py` (38): socket permissions, double daemon, stale
  socket, request validation, long-poll, gapless cursor, truncated
  ring, complete JSONL seq, memory + cross-daemon flock leases, target
  held by escalation, stop, shutdown, resolve, restart after SIGKILL
  (aborted, escalation, target held, no new kernel events, append-only
  log with a truncated line), real HTTP/CLI adapters through the
  daemon, cli.py subprocess.
- `test_cli_adapter.py` (30): contract, allowlist without spawn,
  preconditions, hang killed, grandchildren killed, output flood, env
  not leaking, close.
- `test_fuzz.py`: 5000 random cases per `python3 -m unittest` (60,000
  cases with 3 seeds during development) with no violations of
  invariants I1–I10; kernel mutants (ignore confidence / ignore
  staleness) are caught.
- `bench.py` -> `BENCHMARK.md`.

### Honest stage 3 limits

- The log is not rotated; a restart reads the whole log (O(log size)).
  By default it only writes without fsync: it survives a process
  crash, not necessarily a power loss (`--fsync` is available).
- Access control is only "same uid". Any process owned by this uid can
  start/stop runs; there is no per-endpoint token/role.
- Target identity is string-based: `http:localhost:P` and
  `http:127.0.0.1:P` count as different targets.
- HTTP presets can be pointed at any loopback port owned by anyone on
  this machine (the payload keeps the fixture shape). For a real
  adapter, base_url should also be part of the registry, not come from
  the client.
- A run whose adapter hangs beyond the join limit at shutdown (5 s) can
  outlive the log; its events are dropped and counted.
- The fuzz uses a synthetic environment and a FakeClock; hang paths are
  tested separately with real time, not in the fuzz.
- Perception is not yet connected to the adapters; there is no Android,
  browser, desktop, or game adapter yet. There are no combat/3D
  reflexes.

---

## Implementation status (19 Dec 2026, stage 4)

### Layers that exist

```
Muse ── supervisor.py (follow long-poll, escalation package, explicit decisions)
  │        └── cli.py (Unix socket client)
daemon.py ── fixed adapter registry: sim | http fixture_job | cli fixture_job | browser fixture_web
  │
kernel.Executor
  │
BrowserAdapter (browser_adapter.py) ── cdp.py (DevTools pipe socketpair + synchronous CDP, no TCP port)
  │        └── ChromiumProcess: local headless Chromium, temporary profile, process group
fixture_web.py (loopback, 24 fault variants)
```

### Stage 4 decisions and their reasons

1. **Classification + check + action in ONE JS task.** click/type are
   sent as a single `Runtime.evaluate` that reclassifies the page,
   checks state == `Action.rule_state`, that the element is exactly
   one/visible/enabled/not covered/inside the dialog if there is a
   dialog, then acts. Page JS is single-threaded, so there is no window
   in which layout or page scripts can intervene between the check and
   the action. This closes the observe→act race on the browser side
   (the counterpart of the HTTP adapter's `if_state`). The price: DOM
   events have `isTrusted=false`. `Input.dispatchMouseEvent` (trusted
   events) is deliberately not used because coordinates would be
   computed in one call and clicked in another — a popup appearing in
   between would receive a blind click.
2. **Isolated world.** Snapshots and actions run in a separate JS world
   (`Page.createIsolatedWorld`), so page scripts cannot override
   `querySelectorAll`, the `value` setter, etc. The DOM still belongs
   to the page, so the page can still fake its own contents — which is
   why only the loopback fixture is trusted.
3. **JS dialogs hold the renderer.** While an `alert()` is open,
   evaluate is held. The adapter waits for the reply while watching
   for the `Page.javascriptDialogOpening` event (stopping the wait =
   state `js_dialog`), and every action carries a wall-clock deadline
   so an action script that only gets to run after the dialog is closed
   later rejects itself. A dialog appearing while waiting for an action
   reply = `ok=False` "effect unknown" (conservative).
4. **Pending navigation is tracked from events, not asked about.**
   Measured: `Page.getFrameTree` followed by `Runtime.evaluate` is held
   while a cross-document navigation has not yet committed (Chromium
   suspends DevTools messages to the renderer). The main frame and
   loaderId are tracked from `Page.frameNavigated`; a pending
   navigation is reported as `unknown(navigating)` immediately
   (without burning a timeout) and actions are rejected. Safeguard:
   after 2 s the snapshot is retried so the flag cannot stick if the
   closing event never arrives.
5. **Built-in sensitive detection cannot be overridden by
   configuration.** Order: JS dialog → about:blank → origin/error page
   → captcha → payment → login → opaque frame (`opaque_frame`) →
   state_rules. Signals are searched in the document, open shadow
   roots, and visible same-origin iframes; a visible frame whose
   contents cannot be read = unknown (cannot be proven safe = not
   safe). The kernel also treats `captcha_required` as built-in
   sensitive. The adapter rejects any DOM action while the page is
   sensitive (a second layer under the kernel).
6. **Ambiguous = unknown.** Two different state_rules matching, a
   double overlay rule, an invalid rule selector, or nothing matching
   → `unknown` with confidence 0. A visible DOM dialog not recognized
   by an overlay rule → `dialog_open` (the playbook may handle it, but
   the action must still point at an element inside the dialog).
7. **Browser configuration = code.** The `fixture_web` profile's
   `state_rules`, actions, and origin allowlist live in the code
   registry (`daemon.BROWSER_PROFILES`). The daemon client only chooses
   the profile + base_url (literal loopback IP, explicit port, path per
   profile). Chromium is only launched on the run thread after the
   lease is obtained, so a rejected request never spawns a process.
8. **This VM/build's special needs were measured, not guessed.** Root →
   Chromium runs as dedicated uid 61001 WITH the sandbox (measured:
   the renderer in a nested pid namespace + an extra seccomp-bpf
   filter; root+`--no-sandbox` has neither); `nobody` is rejected
   because in some environments it owns the Chromium binary.
   The Muse Browser build → requires a WebGL policy (given an empty
   list) and applies Local Network Access to top-level navigations;
   `--disable-features=LocalNetworkAccess*` has no effect, a `typed`
   transition has no effect, while `--ip-address-space-overrides` per
   host:port of the allowlisted origin works and is the narrowest.
   Flag details: README.
9. **DevTools over a pipe, not a port.** `--remote-debugging-pipe` with
   a Unix socketpair: there is no TCP port other processes or the page
   can reach, and Chromium exits by itself (~0.1 s measured) when the
   parent dies because it reads EOF. Orphan profiles (directories) are
   swept by the daemon at start based on `owner.json` (pid +
   starttime). Daemon shutdown closes adapters whose run thread has not
   finished yet (e.g. still starting).
10. **A supervisor with no decision automation.** `supervisor.py` only
    reads, summarizes, and relays explicit decisions that name the
    exact escalation id (plus an optional `--expect-code`). No retries,
    no automatic new runs. The escalation package is stable (code,
    sensitive, state, filtered observation, transitions, last action,
    decision template).

### Evidence

- `test_cdp.py` (11, without Chromium): NUL framing, deadlines, sizes,
  stale replies, foreign-session events, interruption, cross-thread
  close.
- `test_browser_adapter.py` (40, real Chromium): goal flow, DOM popup,
  JS dialog, login/payment/CAPTCHA without action, missing/ambiguous/
  covered elements, ambiguous state, observe→act race, popup before
  act, JS dialog blocking a click, navigation hang, stuck renderer,
  failed navigation, outside origin, action allowlist without CDP,
  navigation allowlist at construction, sensitive fields, facts
  without input values, seq/captured_at/sent_at contract, browser
  killed, renderer crash, idempotent cross-thread close, failed start;
  review additions: login in iframe/shadow/custom password, opaque
  iframe, contenteditable not leaking, no TCP port, dedicated uid +
  sandbox, LNA to another loopback port (canary), downloads rejected
  (with a positive control), parent SIGKILL → Chromium exits + profile
  swept.
  Every test makes sure the process and temporary profile are gone.
- `test_daemon.TestBrowserDaemon` (3) + daemon SIGKILL during a browser
  run + shutdown closing an adapter that is still starting;
  `test_supervisor.py` (19).
- `bench_browser.py` (numbers in README).

### Honest stage 4 limits

- Proven only: local headless Chromium + a synthetic loopback fixture.
  Not yet real sites, login/accounts, Android, desktop, or games.
- Sandbox + uid 61001 verified only in the development environment; all adapters share
  that uid, the browser process (not the renderer) is not sandboxed, and a sandbox
  escape could leave behind a process that does not name the profile directory.
- DOM events are untrusted; window.open/new tabs and closed shadow
  roots are not handled yet; cross-origin iframes are always `unknown`
  (strict).
- `allow_remote` is not useful yet (the blackhole proxy blocks all
  outside traffic).
- Navigation is not atomic with its precondition check; an action held
  by a dialog depends on the wall clock not jumping backwards.

---

## Global multi-process/event-driven architecture (20 Dec 2026)

The user's proposal: a global intermediary, not Android only; replace
the turn-based chase with concurrently running processes.

- A single Muse instance stays turn-based. What runs in parallel:
  subagents/background tasks that are independent, the daemon (a thread
  per run, different targets), OS-process adapters. The
  observe-act-verify loop is closed in the daemon; Muse wakes only for
  decisions.
- Supervisor interface: a state summary + priority interrupts, not a
  per-step event stream. Implemented as `GET /attention` +
  `Supervisor.attention()`: level-triggered, open escalations sorted by
  priority (sensitive/wedged/daemon > deadline/failed act > unknown)
  then age, a summary of active runs/leases, long-poll. There is no
  automatic resolve.
- The kernel event path no longer appends to the log inside the daemon
  lock (L1 partial); appending run_finished/resolve/start status is
  still inside the lock for the sake of state/lease ordering.
- Next: admission control + resource tokens + a bounded queue with 429,
  three-level deadline/cancel, per-action idempotency, snapshot+
  rotation, metrics/health. Automatic preemption and per-process
  workers are deferred until there is evidence they are needed.
  Exactly-once external effects are not promised; a restart does not
  auto-resume.

---

## Implementation status (20 Dec 2026, Android phases A–D)

The Android adapter was proven on a real device in a supervised
session: a persistent scrcpy-server frame pipe + a libavcodec decoder
per packet (phase A), a START reflex + bounded popup settle with at
most 3 dismissals (phase B), a safe menu tour with verified transitions
(phase C), and the main → mail → back route recorded as a habit
(phase D). The global core (`android_flow.py`, `navigator.py`,
`skeleton.py`, `habit.py`, `perception.py`, `scrcpy_stream.py`) is
separate from app profiles (`profiles/`, e.g. Arknights Bilibili;
device-specific atlas/skeleton mapping results are not included).

Honest limits: not yet an unsupervised daily routine, no combat/3D, no
dedicated desktop/game adapter yet, the habit fast-path is not active
yet, and full priority scheduler/backpressure/deadline support does not
exist yet. Details and numbers: README.md.

## Bridge policy contract (26 Dec 2026)

`bridge_policy.py` is the shared contract from Muse Bridge device
tests, and `policy_vectors/bridge_policy.json` is the golden-vector set
another implementation can run unchanged. Enforcement in this repo is
deliberately at real call sites, not in documentation alone: the dump
gate in `uiautomator_probe.run_uiautomator_dump` (consumed by
`android_live.MappingSession.probe_uiautomator`), the action gate and
kill switch in `AndroidAdapter.act`, and notification/diagnosis
redaction at `daemon.EventLog.append`. Affirmation results can be emitted
to an event sink; `bridge_policy.event_log_sink` adapts them to the
 daemon `EventLog`, the intended persistent sink
rather than a second JSONL recovery path. Shadow is an evaluation
outside the executor's verified-transition path and must not write
habit/fast-path evidence.
