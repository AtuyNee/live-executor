**English** | [Bahasa Indonesia](TESTING.md)

# live-executor testing flow

This document is a real-device test protocol so that every session
produces comparable data, not momentary impressions.

## Goals

- Prove frame eyes, input reflexes, and transition verification.
- Measure real latency: input, frame, classification, menu hops.
- Find honest failures: unknown, ad popups, redirects, loading
  stuck, decoder, network.
- Decide changes based on numbers, not offline benchmarks alone.

## Prerequisites

- User permission for the session and clear action limits.
- A resource/registry claim if using a shared device.
- The latest Wireless debugging connect port from the device screen;
  the old pairing is used if still valid, do not pair again without
  need.
- The main screen; a virtual screen only if proven to work on that
  device.
- One persistent stream/connection, circuit breaker active, no
  restart loop or tunnel flooding.
- Record versions: target application, decoder/libavcodec,
  resolution, stream fps/bitrate, network path.
- Verify the topmost application before any coordinate tap.

## Safety limits

- Normal menu navigation: fast, without layered verification.
- Reversible actions: light verification.
- Gated/forbidden: stop/escalate. Including pull/gacha, buying,
  premium currency, refill, upgrade, delete, login, payment,
  changing account settings.
- No routine force-stop; resume from the current state.
- Blind/stale frame/stable unknown: stop input, escalate.
- Ad popups:
  - A rewarded ad that is genuinely being waited for: wait for it to
    finish (duration elapsed, close/X button appears, reward
    granted), then Back until the main focus screen.
  - Redirect/safelink without a reward: go straight to Back until
    the main focus screen.
  - Do not trust Close/X text inside an ad; prefer Back.
  - If Back opens an exit dialog, choose Cancel.
- Cloud game applications: save quota, exit cleanly, do not claim a
  game stream if only the cloud application menu or an ad is visible.

## Test sequence

1. **Connection** — connect ADB, verify the device is online, model,
   resolution, topmost application, available RAM, network status.
2. **Frame eyes without input** — stream for 60 seconds; record
   frames, fps, pipe_lag p50/p95, final frame_age, maximum gap,
   restarts.
3. **Input** — persistent channel ack vs spawn, n>=15 each; batch of
   3 taps vs serial; record p50/p95/min and unknown effects.
4. **Structure probe** — native application: UIAutomator dump, dump
   time, nodes, safe/reversible/gated elements, child labels read.
   Game/canvas: make sure it is detected as canvas_only.
5. **Safe menu micro-plan** — 3 steps whose expects connect up;
   measure the tap, frame-detected hop, verdict verified /
   changed_unverified / diverged / wait_loading.
6. **Menu tour** — safe menus back to main; record each menu hop,
   unknown near a template, popups and how they are dismissed.
7. **Cloud game streaming** — enter the service, Play the game,
   loading, title screen, in-game popups, in-game menus. Measure the
   menu_idle vs transition tiers. Distinguish game frames from
   ads/cloud menus.
8. **Recovery** — unknown, long loading, rewarded ad, redirect, exit
   dialog, frames stopping. Make sure stopping/Back is correct.
9. **Cleanup** — return to Home/main, exit the cloud session,
   disconnect cleanly, turn off the forwarder, release the claim,
   send the log.

## Required metrics

- Observation time and connection port/path (without secrets).
- Effective fps, pipe_lag p50/p95, frame_age, maximum frame gap.
- Input ack p50/p95/min, batch vs serial.
- UIAutomator dump time, nodes, safe/reversible/gated.
- Menu hops: tap ms, frame detection ms, verdict.
- Available RAM at start/end, signs of the application/network being
  killed by the system.
- Restarts, reconnects, unknown, diverged, loading_stuck.
- The exact stage reached; failures stated as they are.

## Pass/fail criteria

Pass if:

- Fresh frame eyes, pipe_lag p95 < 500 ms, 0 restart loops.
- Safe menu navigation completes without guess taps.
- Gated/ad popups are not clicked automatically.
- Enough numeric data to compare before/after.

Fail/stop if:

- Blind > 2 seconds or a stale frame is used for an action.
- The topmost application does not match the tap target.
- An ad/redirect opens another application and Back does not recover.
- Stable unknown, loading stuck, or a diverged verdict.
- Decoder/library mismatch; do not switch to a slow fallback and
  then claim it is equivalent.

## Data recorded

- A summary of numbers and verdicts, not personal screenshots.
- Evidence frames only if they contain no personal content; delete
  those containing chats/notifications.
- Decision: continue, fix offline, or retest.
- Honest limits: what has not yet been proven.

## Next test: Endfield stream

1. Verify the topmost application = CloudMoon before tapping Play.
2. Tap the Endfield icon once; if an ad/redirect appears, follow the
   rewarded vs redirect rules above, do not tap the ad's Close.
3. Wait for loading/connecting without guess input.
4. Record the title screen, server, in-game popups, main menu.
5. Measure fps/pipe_lag/frame_age per stage and safe menu hops.
6. Exit cleanly before the quota runs out; report the stage reached.

## Bridge policy checks (26 Dec 2026)

- Dump gate: refuse per-hop, recording, accessibility-session, and
  important-action dumps; refuse a second dump in one foreground
  generation and inside cooldown; record every intervention with a
  timestamp; classify idle unbinds separately from churn after dump.
  Measure idle stability without dumps before attributing churn.
- Affirmation: UUIDs are process-independent; the local test checks
  uniqueness over 1,000 creations; timeout and late or
  duplicate answers call the executor zero times; screen requirement
  is rechecked at execution; kill switch cancels pending options; a
  `running` record after restart becomes `failed_unknown_effect`.
- Recording labels: test the full priority table; stale or
  contradictory signals never display Recording.
- Shadow/run: shadow never reports `executed` and never writes habit
  evidence; wrong-screen run escalates with zero taps.
- Data: notification body/title/text and non-allowlist packages never
  reach the event log; unknown diagnosis keys are rejected at the
  write boundary; full screenshots require explicit keyframe opt-in.
