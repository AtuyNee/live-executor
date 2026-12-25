**English** | [Bahasa Indonesia](ALUR.md)

# The intermediary flow, explained simply

The intermediary is not Muse tapping the screen manually while
thinking for a long time. The intermediary is a local program that
serves as the **eyes and reflexes**; Muse is the **supervisor** who
sets the goal and the limits, and handles exceptions.

## One loop of the flow

```
mata frame segar
  -> kenali state layar (main? popup? connecting? unknown?)
  -> cari persegi aman di skeleton (elemen interaktif, bukan dekorasi)
  -> aksi lokal (tap persegi itu)
  -> verifikasi transisi (layar berubah seperti diharapkan?)
  -> lanjut putaran berikutnya
unknown / gated / buta -> berhenti input, eskalasi ke Muse
```

- **Eyes**: one persistent stream provides the latest frame. Old
  frames are discarded, not queued. If frames stop (blind), there
  is no action.
- **Recognize the state**: fingerprint/template of anchor squares,
  not OCR on every frame and not understanding the whole image.
- **Safe squares**: each interactive element is a square containing
  its function, coordinates, risk, and destination screen.
  Decorative/animated elements do not enter the list. Gated/forbidden
  risks (pull, buy, login, refill, upgrade) are never tapped
  automatically.
- **Local action**: the program taps by itself within milliseconds,
  without waiting for Muse to think. This is the bypass for Muse's
  reflex weakness.
- **Verification**: after an action, the screen must change to the
  expected state. If it does not, stop and escalate, rather than
  guessing again.
- **Escalation**: stable unknown, gated, blind, or timeout is passed
  to Muse through the attention channel. Muse decides or asks the
  user. There is no automatic resolve/retry.

## Session entry rules (fix for the 20 Dec 2026 incident)

Phase B incident: the script ran force-stop + launch on every run,
so a game that was loading was closed repeatedly. New rules
(`android_flow.py`, tested offline):

1. **No force-stop in the routine flow.** At all.
2. **Resume from the current state.** A game that is already running
   (loading, START ready, connecting, popup, menu) is continued.
3. **Launch only if the game is proven not to be running**, once.
4. **`ak_connecting` is a valid waiting state.** It is waited out
   patiently (600-second timeout, periodic events every 15 seconds)
   without input and without restart. A black loading screen is
   treated the same way.
5. **Stable unknown = escalate and stop.** Not a re-run.
6. **One persistent stream session** across START -> connecting ->
   main -> menu. There is no separate run that repeats the launch.

## Who does what

| Role | Task |
|---|---|
| Intermediary (daemon/navigator) | eyes, reflexes, verification, patient waiting |
| Muse | goal, limits, skeleton map, exception decisions |
| user | session permission, sensitive decisions (login/buy/pull) |
| Code/review helper tools | help with code/review offline when asked, do not control the device |

## Global vs application profile

The flow above is the global core. State names, packages, square
coordinates, popups, menu tours, and forbidden actions are
application profile data (e.g. `profiles/ak_bilibili.py` + its
atlas/skeleton), not rigid logic in the kernel. Other applications
use the same flow with their own profile.

## Risk tiers (22 Dec 2026, user principle)

Normal navigation is indeed made by developers to be clicked, in
games as well as in ordinary applications. Verification is
proportional to the consequence:

- **fast** — `safe` navigate/dismiss/view_only elements: tap
  directly, matching transition verification does not consume a
  separate step.
- **light** — `reversible`: tap, then verify the transition as usual.
- **escalate** — `gated`/`forbidden` and ad popups (`info.ad`):
  never clicked automatically, whatever their label.
- **structured unknown** — the screen is not yet recognized but the
  UIAutomator probe (`uiautomator_probe.py`) provides `safe`
  navigation candidates: one safe step is tried, not repeated, and
  gated/ads are not chosen. Canvas games are detected as
  `canvas_only`, with no candidates.

## Persistent input channel + micro-playbook (22 Dec 2026)

- **Persistent input channel** (`input_channel.py`): one long-lived
  `adb shell` process, `input ...` commands via stdin, a unique
  completion marker per action. The one-shot runner fallback is used
  only if the channel dies before the command is sent. Ack timeout =
  unknown effect: there is no retry/fallback of the same action.
  A circuit breaker prevents process/tunnel flooding. Local benchmark
  (`bench_input_channel.py`, /bin/sh standing in for adb shell,
  n=200): persistent p50 0.038 ms vs spawn/action p50 0.991 ms of
  local overhead. That is not device/network latency.
- **Micro-playbook** (`micro_playbook.py`): the supervisor provides
  a 1-5 step plan (target 3-5) once; it is validated against the
  skeleton before running (gated/forbidden/ad popup elements reject
  the whole plan), run locally by the Navigator, and stops escalating
  if a recognized screen deviates from the prediction
  (`micro_diverged`, without an additional tap).

## Real device data (22 Dec 2026)

- UIAutomator Settings probe: child labels are merged into the
  clickable parent; result 17 safe, 2 reversible, 0 gated. XML dump
  3.9-4.1 seconds, too slow for verification at every hop.
- The persistent input channel acked cleanly over the network, but
  was not faster on a real device: p50 525.1 ms vs spawn 495.7 ms.
  The dominant cost is the input command on the device + network.
- A batch of 3 taps in one shell won clearly: 473-535 ms vs serial
  1,079-1,712 ms.
- The scrcpy decoder accepts verified libavcodec/libavutil pairs
  62/60 and 63/61; other versions are rejected fail-loud.
- Menu micro-plan with frames: hops changed in 591-1,625 ms, verdict
  `changed_unverified` because there is not yet a destination screen
  template.
- The Endfield cloud game stream via CloudMoon was not reached in
  this test: a Gemini ad/redirect opened and the Close text actually
  opened another application. Ad frame numbers are not proof of a
  game stream.
- Ad lesson: a rewarded ad is waited out to completion (duration
  elapsed, close/X button appears, reward granted), then Back; a
  redirect without a reward goes straight to Back until the main
  focus screen. Do not trust Close/X text inside an ad.

## Affirmation-first flow (26 Dec 2026)

Prepare options before asking: each option already carries its local
plan/batch, context, risk, screen requirement, and expiry. One tap
executes that local plan without another model round-trip; timeout or
ignoring the prompt executes nothing. Recheck the screen requirement at
execution time, record `running` and the terminal result, and show the
result before the prompt disappears. Collect screen data continuously
in batches with honest pause/gap labels instead of returning to the
dashboard for every capture. Treat a hierarchy dump as an intervention
that can churn accessibility services: initial native probe only,
never per-hop verification, never while recording or acting.
